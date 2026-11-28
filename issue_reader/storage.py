"""Persistent reader data and verified SQLite storage moves."""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from gi.repository import GLib


DEFAULT_DIRECTORY = Path(GLib.get_user_state_dir()) / "issue-reader"
CONFIG_PATH = Path(GLib.get_user_config_dir()) / "issue-reader" / "storage.json"
DATABASE_NAME = "reader.sqlite3"
_TABLES = ("settings", "translations", "translation_versions")
_HARDLINK_UNAVAILABLE = {errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EXDEV}
_SQLITE_LOCK_START = 0x40000000
_SQLITE_LOCK_LENGTH = 512
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, text TEXT);
    CREATE TABLE IF NOT EXISTS translation_versions (
        key TEXT PRIMARY KEY, previous TEXT NOT NULL DEFAULT '', candidate TEXT NOT NULL DEFAULT ''
    );
"""


class StorageError(Exception):
    """Storage operation failed with a message suitable for the reader."""


def _selected_directory():
    try:
        fd = os.open(CONFIG_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return DEFAULT_DIRECTORY, False
    except OSError as exc:
        raise StorageError(f"无法读取存储位置设置。\n{CONFIG_PATH}") from exc

    try:
        with os.fdopen(fd, encoding="utf-8") as config:
            if not stat.S_ISREG(os.fstat(config.fileno()).st_mode):
                raise ValueError("not a regular file")
            pointer = json.load(config)
        directory = pointer.get("directory") if isinstance(pointer, dict) else None
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            raise ValueError("invalid storage directory")
        return Path(directory), True
    except (OSError, ValueError) as exc:
        raise StorageError(f"存储位置设置无法读取或格式有误。\n{CONFIG_PATH}") from exc


def _connect(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise StorageError(f"阅读器数据库必须是普通文件。\n{path}")
    for sidecar in _sidecar_paths(path):
        try:
            mode = sidecar.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise StorageError(f"阅读器数据库日志必须是普通文件。\n{sidecar}")
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)


def _sidecar_paths(path):
    return [path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")]


def _fsync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_directory(directory):
    existing = directory
    while not existing.exists():
        existing = existing.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    while directory != existing:
        directory = directory.parent
        _fsync_directory(directory)


def _write_pointer(directory):
    _make_directory(CONFIG_PATH.parent)
    if os.path.lexists(CONFIG_PATH) and not stat.S_ISREG(CONFIG_PATH.lstat().st_mode):
        raise StorageError(f"存储位置设置必须是普通文件。\n{CONFIG_PATH}")
    fd, filename = tempfile.mkstemp(prefix=".storage-", dir=CONFIG_PATH.parent)
    staged = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as config:
            json.dump({"directory": str(directory)}, config, ensure_ascii=False)
            config.write("\n")
            config.flush()
            os.fsync(config.fileno())
        os.replace(staged, CONFIG_PATH)
    finally:
        staged.unlink(missing_ok=True)

    try:
        _fsync_directory(CONFIG_PATH.parent)
    except OSError:
        # The new pointer is already visible. Preserve the old file as well as the new one.
        logging.exception("Could not sync the reader storage configuration directory")
        return False
    return True


def _verify_backup(source, backup):
    if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise StorageError("迁移后的数据库完整性检查失败。")
    schema = "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    if source.execute(schema).fetchall() != backup.execute(schema).fetchall():
        raise StorageError("迁移后的数据库结构与原库不一致。")
    for table in _TABLES:
        query = f"SELECT * FROM {table} ORDER BY key"
        before, after = source.execute(query), backup.execute(query)
        if any(original != copied for original, copied in zip_longest(before, after)):
            raise StorageError("迁移后的数据与原库不一致。")


def _remove_unpublished(path, identity):
    try:
        if os.path.samestat(path.lstat(), identity):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logging.exception("Could not remove the unpublished reader database")


def _publish_database(stage, destination):
    identity = stage.lstat()
    try:
        os.link(stage, destination, follow_symlinks=False)
        return identity, False
    except OSError as exc:
        if exc.errno not in _HARDLINK_UNAVAILABLE:
            raise

    # An exclusive create keeps user files safe on filesystems without hard links.
    with stage.open("rb") as source:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        identity = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
        except BaseException:
            _remove_unpublished(destination, identity)
            raise
    return identity, True


def _remove_old_database(path, identity):
    busy = f"原位置的数据库仍在使用或有未清理的日志，旧文件保留在原处。\n{path}"
    changed = f"原位置的数据库文件已变化，当前文件保留在原处。\n{path}"
    try:
        if any(os.path.lexists(sidecar) for sidecar in _sidecar_paths(path)):
            return busy
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not os.path.samestat(os.fstat(fd), identity):
                return changed
            # SQLite readers and writers hold POSIX byte-range locks here in rollback mode.
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, _SQLITE_LOCK_LENGTH, _SQLITE_LOCK_START)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    return busy
                raise
            if any(os.path.lexists(sidecar) for sidecar in _sidecar_paths(path)):
                return busy
            if not os.path.samestat(path.lstat(), identity):
                return changed
            path.unlink()
        finally:
            os.close(fd)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logging.exception("Could not remove the old reader database")
        return f"无法移除原位置的数据库。\n{path}\n{exc}"
    try:
        _fsync_directory(path.parent)
    except OSError:
        logging.exception("Could not sync the removal of the old reader database")
        return f"旧数据库已移除，文件系统尚未确认保存此次删除。\n{path}"
    return ""


class ReaderStore:
    def __init__(self):
        directory, configured = _selected_directory()
        db = None
        try:
            self.path = directory.resolve() / DATABASE_NAME
            exists = os.path.lexists(self.path)
            if configured and not exists:
                raise StorageError(f"找不到已选存储位置中的阅读器数据库。\n{self.path}")
            if not exists:
                _make_directory(self.directory)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            identity = self.path.lstat()
            db = _connect(self.path)
            if exists:
                objects = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
                if not set(_TABLES[:2]).issubset(objects):
                    raise StorageError(f"该文件不是可识别的阅读器数据库。\n{self.path}")
                if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise StorageError(f"阅读器数据库完整性检查失败。\n{self.path}")
            db.executescript(f"BEGIN IMMEDIATE;\n{_SCHEMA}\nCOMMIT;")
            if not os.path.samestat(identity, self.path.lstat()):
                raise StorageError(f"打开期间数据库文件已变化。\n{self.path}")
        except (StorageError, OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            if db is not None:
                db.close()
            if isinstance(exc, StorageError):
                raise
            raise StorageError(f"无法打开阅读器数据库。\n{directory / DATABASE_NAME}\n{exc}") from exc
        self.db = db
        self._identity = identity
        self.backup_path: Path | None = None
        self.cleanup_warning = ""

    @property
    def directory(self):
        return self.path.parent

    def move_to(self, directory: Path) -> bool:
        """Move the current store to another directory on the connection's owning thread."""
        self.cleanup_warning = ""
        stage = None
        published_identity = None
        adopted = False
        target_db = None
        try:
            destination = Path(directory).expanduser().resolve() / DATABASE_NAME
            if destination == self.path:
                return False
            if any(os.path.lexists(path) for path in [destination, *_sidecar_paths(destination)]):
                raise StorageError(f"目标目录已有同名数据库或数据库日志。请选另一个目录。\n{destination}")
            if self.db.in_transaction:
                raise StorageError("阅读器数据库正在写入，请稍后重试。")
            _make_directory(destination.parent)
            fd, filename = tempfile.mkstemp(prefix=".reader-sqlite-", dir=destination.parent)
            stage = Path(filename)
            os.close(fd)

            old_path, old_db, old_identity = self.path, self.db, self._identity
            if not os.path.samestat(old_path.lstat(), old_identity):
                raise StorageError(f"原位置的数据库文件已变化，请重开阅读器再迁移。\n{old_path}")
            with closing(_connect(old_path)) as guard:
                # Readers can continue while the source write lock protects the snapshot.
                guard.execute("BEGIN IMMEDIATE")
                with closing(_connect(stage)) as backup:
                    old_db.backup(backup)
                    if backup.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                        raise StorageError("无法将迁移数据保存为独立的数据库文件。")
                    _verify_backup(old_db, backup)
                with stage.open("rb") as database_file:
                    os.fsync(database_file.fileno())
                published_identity, copied = _publish_database(stage, destination)
                _fsync_directory(destination.parent)
                if not os.path.samestat(published_identity, destination.lstat()):
                    raise StorageError("迁移期间目标文件已变化，请选另一个目录。")
                target_db = _connect(destination)
                if copied:
                    _verify_backup(old_db, target_db)
                    if not os.path.samestat(published_identity, destination.lstat()):
                        raise StorageError("迁移期间目标文件已变化，请选另一个目录。")
                synced = _write_pointer(destination.parent)
                self.db, self.path, self._identity = target_db, destination, published_identity
                adopted = True
                old_db.close()
            if synced:
                self.cleanup_warning = _remove_old_database(old_path, old_identity)
            else:
                self.cleanup_warning = f"新位置设置尚未确认写入磁盘，旧文件暂时保留在原处。\n{old_path}"
            return True
        except FileExistsError as exc:
            raise StorageError("目标目录已出现同名文件。请选另一个目录。") from exc
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise StorageError(f"无法迁移阅读器数据库。\n{directory}\n{exc}") from exc
        finally:
            if target_db is not None and not adopted:
                target_db.close()
            if published_identity is not None and not adopted:
                _remove_unpublished(destination, published_identity)
            if stage is not None:
                try:
                    stage.unlink(missing_ok=True)
                except OSError:
                    logging.exception("Could not remove temporary reader database files")

    def setting(self, key, default=None):
        result = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(result[0]) if result is not None else default

    def set_setting(self, key, value):
        with self.db:
            self.db.execute("REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def translation(self, key):
        result = self.db.execute("SELECT text FROM translations WHERE key = ?", (key,)).fetchone()
        return result[0] if result is not None else ""

    def set_translation(self, key, text):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO translations VALUES (?, ?)", (key, text))

    def translation_versions(self, key):
        result = self.db.execute(
            "SELECT previous, candidate FROM translation_versions WHERE key = ?", (key,)
        ).fetchone()
        previous, candidate = result or ("", "")
        return {"previous": previous, "candidate": candidate}

    def set_candidate(self, key, text):
        if not text:
            return False
        with self.db:
            result = self.db.execute("""
                INSERT INTO translation_versions (key, candidate)
                SELECT key, ? FROM translations WHERE key = ? AND text <> ?
                ON CONFLICT (key) DO UPDATE SET candidate = excluded.candidate
            """, (text, key, text))
            return result.rowcount > 0

    def choose_translation(self, key, choice, expected):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.translation(key)
            versions = self.translation_versions(key)
            previous, candidate = versions["previous"], versions["candidate"]
            target = previous if choice == "previous" else candidate
            if not current or not target or target != expected:
                return False
            if choice == "current":
                candidate = ""
            elif choice == "candidate":
                current, previous, candidate = candidate, current, ""
            elif choice == "previous":
                current, previous = previous, current
                if candidate == current:
                    candidate = ""
            else:
                return False
            self.db.execute("UPDATE translations SET text = ? WHERE key = ?", (current, key))
            self.db.execute(
                "UPDATE translation_versions SET previous = ?, candidate = ? WHERE key = ?",
                (previous, candidate, key),
            )
            return True
