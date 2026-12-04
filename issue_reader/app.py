#!/usr/bin/python3
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
try:
    gi.require_version("WebKit2", "4.1")
except ValueError:
    gi.require_version("WebKit2", "4.0")
from gi.repository import Gio, GLib, Gtk, WebKit2

from epub import load_issue
from storage import ReaderStore, StorageError
from translate import (
    CACHE_VERSION, HY_CACHE_VERSION, HY_MODEL, MODEL, TranslationError, restart_hy, translate, translate_hy,
)

APP_ID = "local.issue.Reader"
APP_NAME = "Lingua"
APP_DIR = Path(__file__).resolve().parent
DEFAULT_ENGINE = "hy"
ENGINE_MODELS = {"hy": (HY_MODEL, HY_CACHE_VERSION), "argos": (MODEL, CACHE_VERSION)}
AUTO_RETRY_DELAYS = (5, 15)
APPEARANCE_RANGES = {
    "sidebarWidth": (295, 200, 560),
    "sidebarFontSize": (13, 11, 24),
    "bodyZoom": (100, 50, 250),
}


@dataclass(frozen=True)
class TranslationJob:
    generation: int
    article: int
    block: int
    engine: str
    section: int | None = None
    review_key: str | None = None
    # Automatic attempts share the ordinary job identity for cache and batch deduplication.
    auto_epoch: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class TranslationFailure:
    text: str
    restart_recommended: bool = False


@dataclass
class TitleBatch:
    total: int
    pending: dict[TranslationJob, str]
    completed: int = 0
    failed: int = 0
    working: TranslationJob | None = None


class ReaderWindow(Gtk.ApplicationWindow):
    def __init__(self, application, store=None):
        super().__init__(application=application, title=APP_NAME)
        self.set_default_size(1180, 840)
        self.set_size_request(680, 460)
        try:
            self.set_icon_from_file(str(APP_DIR / "Lingua.png"))
        except GLib.Error:
            logging.exception("Could not load the Lingua application icon")

        self.store = store if store is not None else ReaderStore()
        self.path: Path | None = None
        self.startup_paths: list[Path] = []
        self.opened: dict[str, dict] = {}
        self.tab_order: list[str] = []
        self.pending_paths: dict[str, int] = {}
        self.desired_path: str | None = None
        self.document_revision = 0
        self.position_request = 0
        self.pending_activation: tuple[int, str] | None = None
        self.close_request: int | None = None
        self.sections = []
        self.articles = []
        self.article_index = -1
        self.showing_cover = False
        self.generation = 0
        self.load_sequence = 0
        self.ready = False
        self.closed = False
        self.auto = bool(self.store.setting("auto", True))
        saved_appearance = self.store.setting("appearance")
        self.appearance = self.appearance_preferences(saved_appearance)
        if saved_appearance is not None and saved_appearance != self.appearance:
            self.store.set_setting("appearance", self.appearance)
        self.engine = self.store.setting("engine", DEFAULT_ENGINE)
        if not isinstance(self.engine, str) or self.engine not in ENGINE_MODELS:
            self.engine = DEFAULT_ENGINE
        self.visible: list[int] = []
        self.manual: deque[TranslationJob] = deque()
        self.section_queue: deque[int] = deque()
        self.title_batch: TitleBatch | None = None
        self.failed: dict[tuple[int, int], TranslationFailure] = {}
        self.auto_retry_epoch = 0
        self.auto_retry_attempts: dict[TranslationJob, int] = {}
        self.auto_retry_timers: dict[TranslationJob, tuple[int, object]] = {}
        self.active: dict[str, tuple[TranslationJob, threading.Event]] = {}
        self.hy_restart_cancel: threading.Event | None = None
        self.chooser = None

        manager = WebKit2.UserContentManager()
        manager.connect("script-message-received::reader", self.on_message)
        manager.register_script_message_handler("reader")
        self.view = WebKit2.WebView(
            web_context=WebKit2.WebContext.new_ephemeral(), user_content_manager=manager
        )
        self.view.connect("decide-policy", self.decide_policy)
        self.view.connect("context-menu", lambda *_: True)
        self.add(self.view)
        self.view.load_html((APP_DIR / "reader.html").read_text(encoding="utf-8"))

    def decide_policy(self, _view, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri == "about:blank":
                return False
        elif kind == WebKit2.PolicyDecisionType.RESPONSE:
            return False
        decision.ignore()
        return True

    def send(self, message_type, **fields):
        if self.closed:
            return
        payload = json.dumps({
            "type": message_type, "issue": str(self.path) if self.path else None,
            "revision": self.document_revision, **fields,
        })
        script = f"window.readerReceive({payload})"
        self.view.evaluate_javascript(script, -1, None, None, None)

    def status(self, text, *, error=False, loading=False):
        self.send("status", text=text, error=error, loading=loading)

    def on_message(self, _manager, result):
        try:
            message = json.loads(result.get_js_value().to_string())
        except (TypeError, ValueError):
            return
        if not isinstance(message, dict):
            return

        action = message.get("action")
        if not isinstance(action, str):
            return
        if action == "ready":
            if not self.ready:
                self.ready = True
                try:
                    icon = base64.b64encode((APP_DIR / "Lingua.png").read_bytes()).decode("ascii")
                    self.send("branding", icon=f"data:image/png;base64,{icon}")
                except OSError:
                    logging.exception("Could not load the Lingua brand image")
                self.send("engine", engine=self.engine)
                self.send("appearance", preferences=self.appearance)
                self.send_storage_location()
                if self.startup_paths:
                    paths = self.startup_paths
                else:
                    previous = self.store.setting("last_issue")
                    saved = self.store.setting("session_tabs")
                    if isinstance(saved, list):
                        paths = [Path(item) for item in saved if isinstance(item, str) and Path(item).is_file()]
                    else:
                        paths = [Path(previous)] if isinstance(previous, str) and Path(previous).is_file() else []
                for path in paths:
                    self.open_issue(path)
                if not self.startup_paths and paths and previous and Path(previous) in paths:
                    self.desired_path = str(Path(previous).resolve())
                if not paths:
                    self.send_tabs()
                    self.send("empty")
            return
        if action == "open":
            self.open_dialog()
            return
        if action == "storage-settings":
            self.storage_settings()
            return
        if action == "restart-hy":
            self.request_hy_restart()
            return
        if action not in {"appearance"} and (
            message.get("issue") != (str(self.path) if self.path else None)
            or message.get("revision") != self.document_revision
        ):
            return
        if action == "position-saved":
            request = message.get("request")
            if type(request) is not int or not (
                request == self.close_request
                or (self.pending_activation and request == self.pending_activation[0])
            ):
                return
            self.save_message_position(message)
            if request == self.close_request and self.close_request is not None:
                self.destroy()
            elif self.pending_activation and request == self.pending_activation[0]:
                _, identifier = self.pending_activation
                self.pending_activation = None
                self.activate_issue(identifier)
            return
        if action in {"select-tab", "close-tab"}:
            identifier = message.get("id")
            if isinstance(identifier, str) and identifier in self.opened:
                self.save_message_position(message)
                if action == "select-tab":
                    self.desired_path = identifier
                    self.pending_activation = None
                    self.activate_issue(identifier)
                else:
                    self.close_tab(identifier)
            return
        if action == "show-cover":
            self.save_message_position(message)
            self.show_cover()
            return
        if action == "read-article":
            if self.path and self.articles:
                index, offset, anchor = self.restore_progress()
                self.select_article(index, offset, anchor=anchor)
            return
        if self.showing_cover and action in {"progress", "visible", "translate", "retranslate", "choose-translation"}:
            return
        if action == "appearance":
            preferences = self.appearance_preferences(message.get("preferences"), self.appearance)
            if preferences != self.appearance:
                self.appearance = preferences
                self.store.set_setting("appearance", preferences)
            return
        if action == "engine":
            engine = message.get("engine")
            if isinstance(engine, str) and engine in ENGINE_MODELS:
                self.select_engine(engine, self.offset(message.get("offset")), message.get("anchor"))
            return
        if action == "auto" and type(message.get("enabled")) is bool:
            self.set_auto_translation(message["enabled"])
            return
        if self.engine == "hy" and self.hy_restart_cancel is not None and action in {
            "translate", "retranslate", "translate-section", "translate-all-titles",
        }:
            return
        if action in {"translate-all-titles", "cancel-all-titles"}:
            if message.get("engine") == self.engine:
                if action == "translate-all-titles":
                    self.start_title_batch(message.get("sections"))
                else:
                    self.cancel_title_batch()
            return
        if action == "translate-section" and message.get("engine") == self.engine:
            section = message.get("section")
            if (
                type(section) is int and 0 <= section < len(self.sections)
                and message.get("title") == self.sections[section]["title"]
            ):
                self.request_section_translation(section)
            return

        index = message.get("article")
        if type(index) is not int or not 0 <= index < len(self.articles):
            return
        if action == "article":
            self.select_article(index, self.offset(message.get("offset")))
        elif index == self.article_index:
            if message.get("engine", self.engine) != self.engine:
                return
            if action == "progress":
                self.save_progress(self.offset(message.get("offset")), self.anchor(message.get("anchor")))
            elif action == "visible" and isinstance(message.get("blocks"), list):
                self.visible = [i for i in message["blocks"][:6] if type(i) is int]
                self.next_translation()
            elif action == "translate" and type(message.get("block")) is int:
                self.request_translation(message["block"])
            elif action in {"retranslate", "choose-translation"} and message.get("engine") == self.engine:
                block = message.get("block")
                if type(block) is not int or block < 0:
                    return
                source = self.source(block)
                if not source or message.get("source") != source:
                    return
                if action == "retranslate":
                    self.request_retranslation(block)
                else:
                    choice, expected = message.get("choice"), message.get("expected")
                    if choice in ("candidate", "current", "previous") and isinstance(expected, str):
                        self.choose_translation(block, choice, expected)

    @staticmethod
    def appearance_preferences(preferences, fallback=None):
        values = dict(preferences) if isinstance(preferences, dict) else {}
        legacy_size = values.get("bodyFontSize")
        if (
            "bodyZoom" not in values and type(legacy_size) in (int, float)
            and (type(legacy_size) is int or math.isfinite(legacy_size))
        ):
            values["bodyZoom"] = round(max(14, min(32, legacy_size)) / 18 * 100)
        result = {}
        for name, (default, lower, upper) in APPEARANCE_RANGES.items():
            value = values.get(name)
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                value = fallback[name] if fallback is not None else default
            result[name] = max(lower, min(upper, value))
        previous_layout = fallback.get("readingLayout", "columns") if fallback else "columns"
        layout = values.get("readingLayout", previous_layout)
        result["readingLayout"] = layout if isinstance(layout, str) and layout in {"stacked", "columns"} else previous_layout
        return result

    @staticmethod
    def offset(value):
        if type(value) in (int, float) and 0 <= value <= 10_000_000:
            return int(value)
        return 0

    @staticmethod
    def anchor(value):
        if isinstance(value, dict):
            block, delta = value.get("block"), value.get("delta")
            if type(block) is int and type(delta) in (int, float) and abs(delta) <= 10_000_000:
                anchor = {"block": block, "delta": delta}
                fragment = value.get("fragment")
                if type(fragment) is int and 0 <= fragment <= 100_000:
                    anchor["fragment"] = fragment
                part, text_offset = value.get("part"), value.get("textOffset")
                if (
                    isinstance(part, str) and part in {"original", "translation"}
                    and type(text_offset) is int and 0 <= text_offset <= 10_000_000
                ):
                    anchor.update(part=part, textOffset=text_offset)
                return anchor
        return None

    def receive_path(self, path):
        self.receive_paths([path])

    def receive_paths(self, paths):
        if self.ready:
            for path in paths:
                self.open_issue(path)
        else:
            self.startup_paths.extend(paths)

    def save_message_position(self, message):
        if (self.path and not self.showing_cover and message.get("article") == self.article_index
            and message.get("engine") == self.engine):
            self.save_progress(self.offset(message.get("offset")), self.anchor(message.get("anchor")))

    def send_storage_location(self):
        self.send("storage-location", path=str(self.store.path), directory=str(self.store.directory))

    def storage_settings(self):
        dialog = Gtk.Dialog(title="翻译存储位置", transient_for=self, modal=True)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.add_button("打开文件夹", Gtk.ResponseType.ACCEPT)
        dialog.add_button("更改位置…", Gtk.ResponseType.APPLY)
        box = dialog.get_content_area()
        box.set_border_width(20)
        box.set_spacing(12)
        label = Gtk.Label(label="译文、新旧版本和阅读记录保存在：", xalign=0)
        box.add(label)
        location = Gtk.Label(label=str(self.store.directory), xalign=0)
        location.set_selectable(True)
        location.set_line_wrap(True)
        location.set_max_width_chars(65)
        box.add(location)
        note = Gtk.Label(label="更改位置会迁移现有数据。迁移完成后，原位置的数据库会被移除。", xalign=0)
        note.set_line_wrap(True)
        box.add(note)
        dialog.show_all()
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.APPLY:
            self.choose_storage_directory()
        elif response == Gtk.ResponseType.ACCEPT:
            try:
                Gio.AppInfo.launch_default_for_uri(self.store.directory.as_uri(), None)
            except GLib.Error as exc:
                self.status(f"无法打开文件夹：{exc.message}", error=True)

    def choose_storage_directory(self):
        if self.chooser is not None:
            return
        self.chooser = Gtk.FileChooserNative.new(
            "选择翻译存储文件夹", self, Gtk.FileChooserAction.SELECT_FOLDER, "迁移到此处", "取消"
        )
        self.chooser.set_current_folder(str(self.store.directory))
        self.chooser.set_create_folders(True)
        self.chooser.connect("response", self.on_storage_chosen)
        self.chooser.show()

    def on_storage_chosen(self, chooser, response):
        filename = chooser.get_filename()
        chooser.destroy()
        self.chooser = None
        if response != Gtk.ResponseType.ACCEPT or not filename:
            return
        try:
            moved = self.store.move_to(Path(filename))
        except StorageError as exc:
            dialog = Gtk.MessageDialog(transient_for=self, modal=True,
                message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                text="存储位置未更改")
            dialog.format_secondary_text(str(exc))
            dialog.run()
            dialog.destroy()
            return
        self.send_storage_location()
        if moved and self.store.cleanup_warning:
            self.status(self.store.cleanup_warning, error=True)
        else:
            self.status("现有译文和阅读记录已迁移。" if moved else "当前已使用这个存储位置。")

    def open_dialog(self):
        if self.chooser is not None:
            return
        self.chooser = Gtk.FileChooserNative.new(
            "打开 EPUB 期刊（可多选）", self, Gtk.FileChooserAction.OPEN, "打开", "取消"
        )
        self.chooser.set_select_multiple(True)
        file_filter = Gtk.FileFilter()
        file_filter.set_name("EPUB 电子书")
        file_filter.add_mime_type("application/epub+zip")
        file_filter.add_pattern("*.[eE][pP][uU][bB]")
        self.chooser.add_filter(file_filter)
        directory = self.path.parent if self.path else Path.home()
        if directory.is_dir():
            self.chooser.set_current_folder(str(directory))
        self.chooser.connect("response", self.on_chosen)
        self.chooser.show()

    def on_chosen(self, chooser, response):
        filenames = chooser.get_filenames()
        chooser.destroy()
        self.chooser = None
        if response == Gtk.ResponseType.ACCEPT:
            self.receive_paths([Path(filename) for filename in filenames])

    def open_issue(self, path):
        path = Path(path).resolve()
        identifier = str(path)
        self.desired_path = identifier
        self.pending_activation = None
        if identifier in self.opened:
            self.request_activation(identifier)
            return
        if identifier in self.pending_paths:
            return
        self.load_sequence += 1
        sequence = self.load_sequence
        self.pending_paths[identifier] = sequence
        self.tab_order.append(identifier)
        self.status("正在打开期刊…", loading=True)
        threading.Thread(target=self.read_issue, args=(sequence, path), daemon=True).start()

    def read_issue(self, sequence, path):
        try:
            issue = load_issue(path)
        except (ValueError, OSError) as exc:
            GLib.idle_add(self.issue_failed, sequence, path, str(exc))
        except Exception:
            logging.exception("Could not read EPUB")
            GLib.idle_add(self.issue_failed, sequence, path, "无法读取这本 EPUB。")
        else:
            GLib.idle_add(self.issue_loaded, sequence, path, issue)

    def issue_failed(self, sequence, path, error):
        identifier = str(path)
        if self.closed or self.pending_paths.get(identifier) != sequence:
            return
        del self.pending_paths[identifier]
        self.tab_order.remove(identifier)
        self.status(f"{path.name}：{error}", error=True, loading=bool(self.pending_paths))
        if self.desired_path == identifier:
            self.desired_path = str(self.path) if self.path else next(iter(self.opened), None)
            if self.path is None and self.desired_path:
                self.request_activation(self.desired_path)

    def issue_loaded(self, sequence, path, issue):
        identifier = str(path)
        if self.closed or self.pending_paths.get(identifier) != sequence:
            return
        del self.pending_paths[identifier]
        self.opened[identifier] = issue
        self.persist_tabs()
        self.send_tabs()
        if self.desired_path == identifier or (self.path is None and not self.pending_paths):
            self.request_activation(identifier)
        elif not self.pending_paths:
            self.status("", loading=False)

    def persist_tabs(self):
        self.store.set_setting("session_tabs", [key for key in self.tab_order if key in self.opened])

    def send_tabs(self):
        self.send("tabs", active=str(self.path) if self.path else None, tabs=[
            {"id": key, "title": self.opened[key]["title"], "filename": Path(key).name}
            for key in self.tab_order if key in self.opened
        ])

    def request_activation(self, identifier):
        if self.path and self.ready and str(self.path) != identifier:
            self.position_request += 1
            self.pending_activation = (self.position_request, identifier)
            self.send("save-position", request=self.position_request)
        else:
            self.activate_issue(identifier)

    def activate_issue(self, identifier):
        if identifier not in self.opened:
            return
        if self.path and str(self.path) == identifier:
            self.send_tabs()
            self.status("", loading=bool(self.pending_paths))
            return
        self.pending_activation = None
        self.invalidate_translations()
        self.document_revision += 1
        self.path = Path(identifier)
        issue = self.opened[identifier]
        self.sections = issue["sections"]
        self.articles = [
            (section["title"], article)
            for section in self.sections
            for article in section["articles"]
        ]
        self.store.set_setting("last_issue", identifier)
        index, offset, anchor = self.restore_progress()
        self.send_tabs()
        self.send(
            "issue", issueId=identifier, title=issue["title"], article=index, auto=self.auto, engine=self.engine,
            cover=issue.get("cover"),
            sections=[
                {
                    "title": section["title"],
                    "titleTranslation": self.cached_text(section["title"], section=True),
                    "articles": [
                        {
                            "title": article["title"], "subtitle": article["subtitle"],
                            "titleTranslation": self.cached_text(article["title"]),
                        }
                        for article in section["articles"]
                    ],
                }
                for section in self.sections
            ],
        )
        self.article_index = index
        preferred_view = self.store.setting(f"reading_view:{self.path}")
        saved_progress = self.store.setting(f"progress:{self.path}")
        if issue.get("cover") and (preferred_view == "cover" or saved_progress is None):
            self.show_cover()
        else:
            self.select_article(index, offset, anchor=anchor)
        self.status("", loading=bool(self.pending_paths))

    def show_cover(self):
        issue = self.opened.get(str(self.path), {})
        cover = issue.get("cover")
        if not cover:
            return
        self.invalidate_translations()
        self.showing_cover = True
        self.store.set_setting(f"reading_view:{self.path}", "cover")
        self.send("cover", title=issue["title"], cover=cover,
            hasProgress=self.store.setting(f"progress:{self.path}") is not None)

    def close_tab(self, identifier):
        order = [key for key in self.tab_order if key in self.opened]
        index = order.index(identifier)
        self.opened.pop(identifier)
        self.tab_order.remove(identifier)
        self.persist_tabs()
        if self.pending_activation and self.pending_activation[1] == identifier:
            self.pending_activation = None
        if self.path and str(self.path) == identifier:
            remaining = [key for key in self.tab_order if key in self.opened]
            if remaining:
                self.desired_path = remaining[min(index, len(remaining) - 1)]
                self.activate_issue(self.desired_path)
            else:
                self.invalidate_translations()
                self.document_revision += 1
                self.path = None
                self.sections = []
                self.articles = []
                self.article_index = -1
                self.showing_cover = False
                self.desired_path = next(reversed(self.pending_paths), None)
                self.store.set_setting("last_issue", None)
                self.send("empty")
                self.send_tabs()
                self.status("", loading=bool(self.pending_paths))
        else:
            self.send_tabs()

    def on_delete_event(self, *_):
        if not self.path or not self.ready:
            return False
        if self.close_request is None:
            self.position_request += 1
            self.close_request = self.position_request
            self.send("save-position", request=self.close_request)
            GLib.timeout_add(1500, self.finish_close)
        return True

    def finish_close(self):
        if not self.closed:
            self.destroy()
        return False

    def invalidate_translations(self):
        self.cancel_auto_retries()
        self.auto_retry_attempts.clear()
        self.cancel_title_batch()
        self.generation += 1
        self.visible.clear()
        self.manual.clear()
        self.section_queue.clear()
        self.failed.clear()
        for _, cancel in self.active.values():
            cancel.set()

    def select_engine(self, engine, offset, anchor):
        if engine == self.engine:
            return
        self.invalidate_translations()
        self.engine = engine
        self.store.set_setting("engine", engine)
        self.send("engine", engine=engine)
        if self.article_index < 0:
            return
        self.send(
            "toc-translations", engine=engine,
            titles=[self.cached_text(article["title"]) for _, article in self.articles],
        )
        self.send(
            "section-translations", engine=engine,
            titles=[self.cached_text(section["title"], section=True) for section in self.sections],
        )
        if not self.showing_cover:
            self.select_article(self.article_index, offset, anchor=self.anchor(anchor))

    @staticmethod
    def fingerprint(article, block_index):
        if block_index == -2:
            kind, content = "title", article["title"]
        elif block_index == -1:
            kind, content = "subtitle", article["subtitle"]
        elif 0 <= block_index < len(article["blocks"]):
            block = article["blocks"][block_index]
            kind, content = block["kind"], block.get("src") or block["text"]
        else:
            return None
        return hashlib.sha256(f"{kind}\0{content}".encode()).hexdigest()

    def restore_progress(self):
        saved = self.store.setting(f"progress:{self.path}")
        if not isinstance(saved, list) or len(saved) < 2:
            return 0, 0, None
        index, offset, *details = saved
        if type(index) is not int:
            index = 0
        anchor = self.anchor(details[0]) if details else None
        identity = details[1] if len(details) > 1 else None
        if isinstance(identity, dict):
            for field in ("id", "title"):
                value = identity.get(field)
                if value:
                    matches = [i for i, (_, article) in enumerate(self.articles) if article.get(field) == value]
                    if matches:
                        index = min(matches, key=lambda i: abs(i - index))
                        break
        if not 0 <= index < len(self.articles):
            return 0, 0, None

        article = self.articles[index][1]
        if anchor:
            block_index = anchor["block"]
            current = self.fingerprint(article, block_index)
            expected = identity.get("block") if isinstance(identity, dict) else None
            if expected and expected != current:
                matches = [
                    i for i in range(-2, len(article["blocks"]))
                    if self.fingerprint(article, i) == expected
                ]
                anchor = (
                    {**anchor, "block": min(matches, key=lambda i: abs(i - block_index))}
                    if matches else None
                )
            elif not current:
                anchor = None
        return index, self.offset(offset), anchor

    def save_progress(self, offset, anchor=None):
        if self.showing_cover:
            return
        article = self.articles[self.article_index][1]
        identity = {
            "id": article.get("id"),
            "title": article["title"],
            "block": self.fingerprint(article, anchor["block"]) if anchor else None,
        }
        self.store.set_setting(f"progress:{self.path}", [self.article_index, offset, anchor, identity])

    def select_article(self, index, offset, *, anchor=None):
        self.cancel_auto_retries()
        self.showing_cover = False
        self.store.set_setting(f"reading_view:{self.path}", "article")
        self.article_index = index
        self.visible.clear()
        self.manual.clear()
        self.save_progress(offset, anchor)

        section, article = self.articles[index]
        blocks = [dict(block) for block in article["blocks"]]
        for block_index, block in enumerate(blocks):
            source = self.source(block_index)
            block["translatable"] = bool(source)
            if source:
                key = self.cache_key(source, self.engine)
                value = self.store.translation(key)
                if value:
                    block["translation"] = value
                    versions = self.store.translation_versions(key)
                    if any(versions.values()):
                        block["review"] = versions
        self.send(
            "article", article=index, section=section, title=article["title"], engine=self.engine,
            subtitle=article["subtitle"], blocks=blocks, offset=offset, anchor=anchor,
            titleTranslatable=bool(self.source(-2)), subtitleTranslatable=bool(self.source(-1)),
            titleTranslation=self.cached(-2), subtitleTranslation=self.cached(-1),
        )
        for (article_index, block), error in list(self.failed.items()):
            if article_index != index:
                continue
            job = self.job(block)
            cached = self.cached(block)
            if cached:
                del self.failed[(article_index, block)]
                if block == -2:
                    self.translation_update(job, "done", cached)
                continue
            exhausted = self.auto_retry_attempts.get(job, 0) >= len(AUTO_RETRY_DELAYS)
            self.translation_update(
                job, "error", error.text, retryExhausted=exhausted,
                restartRecommended=error.restart_recommended,
            )
        active = self.active.get(self.engine)
        if active and not active[1].is_set():
            if active[0].review_key is not None:
                self.review_update(active[0], "pending")
            elif self.is_current(active[0]):
                self.translation_update(active[0], "pending")

    def source(self, block_index, *, article_index=None):
        index = self.article_index if article_index is None else article_index
        if not 0 <= index < len(self.articles):
            return ""
        article = self.articles[index][1]
        if block_index == -2:
            text = article["title"]
        elif block_index == -1:
            text = article["subtitle"]
        elif 0 <= block_index < len(article["blocks"]):
            block = article["blocks"][block_index]
            text = block["text"] if block["kind"] != "rule" else ""
        else:
            return ""
        return text if any(character.isalpha() for character in text) else ""

    @staticmethod
    def cache_key(source, engine, *, section=False):
        model, version = ENGINE_MODELS[engine]
        if section:
            model += ":section-title-v1"
        return hashlib.sha256(f"{model}\0{version}\0{source}".encode()).hexdigest()

    def cached(self, block_index):
        return self.cached_text(self.source(block_index))

    def cached_text(self, source, *, section=False):
        return self.store.translation(self.cache_key(source, self.engine, section=section)) if source else ""

    def job(self, block, *, review_key=None, automatic=False):
        return TranslationJob(
            self.generation, self.article_index, block, self.engine, review_key=review_key,
            auto_epoch=self.auto_retry_epoch if automatic else None,
        )

    def is_current(self, job):
        return (
            job.generation == self.generation
            and job.engine == self.engine
            and (job.section is not None or job.article == self.article_index)
        )

    def start_title_batch(self, sections):
        if self.title_batch is not None or not self.articles:
            return

        sources = {
            TranslationJob(self.generation, i, -2, self.engine): article["title"]
            for i, (_, article) in enumerate(self.articles)
        }
        if isinstance(sections, list):
            for item in sections:
                section = item.get("section") if isinstance(item, dict) else None
                if type(section) is int and 0 <= section < len(self.sections):
                    source = self.sections[section]["title"]
                    if item.get("title") == source:
                        sources[TranslationJob(self.generation, -1, -1, self.engine, section)] = source

        batch = self.title_batch = TitleBatch(len(sources), {})
        for job, source in sources.items():
            previous_error = None
            if job.section is None:
                self.cancel_auto_retry(job)
                previous_error = self.failed.pop((job.article, job.block), None)
            value = self.cached_text(source, section=job.section is not None)
            if value or not any(character.isalpha() for character in source):
                batch.completed += 1
                self.translation_update(job, "done", value or source)
            else:
                batch.pending[job] = source
                if previous_error is not None:
                    if job.article == self.article_index:
                        self.visible = [block for block in self.visible if block != job.block]
                    self.translation_update(job, "idle")
        self.report_title_batch()
        # Let newly reported viewport work enter the queue first.
        if batch.pending:
            GLib.timeout_add(150, self.next_translation)

    def report_title_batch(self):
        batch = self.title_batch
        if batch is None:
            return
        status = "running" if batch.pending else "done"
        if status == "done":
            self.title_batch = None
        self.send(
            "titles-progress", engine=self.engine, status=status, total=batch.total,
            completed=batch.completed, failed=batch.failed,
        )

    def cancel_title_batch(self, message=""):
        batch, self.title_batch = self.title_batch, None
        if batch is None:
            return
        active = self.active.get(self.engine)
        if active and active[0] == batch.working:
            job, cancel = active
            cancel.set()
            self.translation_update(job, "idle")
        self.send("titles-progress", engine=self.engine, status="idle", total=0, completed=0, failed=0, message=message)

    def keep_requested_title(self, job):
        if self.title_batch is not None and self.title_batch.working == job:
            self.title_batch.working = None

    def request_section_translation(self, section):
        source = self.sections[section]["title"]
        if not any(character.isalpha() for character in source):
            return
        job = TranslationJob(self.generation, -1, -1, self.engine, section)
        cached = self.cached_text(source, section=True)
        if cached:
            self.complete_translation(job, "done", cached)
            return
        active = self.active.get(self.engine)
        if active and active[0] == job and not active[1].is_set():
            self.keep_requested_title(job)
            return
        if section not in self.section_queue:
            self.section_queue.append(section)
            self.translation_update(job, "pending")
            # Give the viewport's paragraph requests time to arrive first.
            GLib.timeout_add(150, self.next_translation)

    def request_translation(self, block_index):
        if not self.source(block_index):
            return
        job = self.job(block_index)
        self.cancel_auto_retry(job)
        value = self.cached(block_index)
        if value:
            self.complete_translation(job, "done", value)
            return
        active = self.active.get(self.engine)
        if active and active[0] == job and not active[1].is_set():
            self.keep_requested_title(job)
            if active[0].auto_epoch is not None:
                self.active[self.engine] = (job, active[1])
            return
        if job not in self.manual:
            self.failed.pop((self.article_index, block_index), None)
            self.manual.append(job)
            self.translation_update(job, "pending")
            self.next_translation()

    def request_retranslation(self, block_index):
        source = self.source(block_index)
        if block_index < 0 or not source:
            return
        key = self.cache_key(source, self.engine)
        if not self.store.translation(key):
            return
        job = self.job(block_index, review_key=key)
        active = self.active.get(self.engine)
        if active and active[0].review_key == key and not active[1].is_set():
            self.review_update(job, "pending")
            return
        if all(queued.review_key != key for queued in self.manual):
            self.manual.append(job)
            self.review_update(job, "pending")
            self.next_translation()

    def choose_translation(self, block_index, choice, expected):
        source = self.source(block_index)
        if block_index < 0 or not source:
            return
        key = self.cache_key(source, self.engine)
        job = self.job(block_index, review_key=key)
        if not self.store.choose_translation(key, choice, expected):
            self.review_update(job, "error", "译文版本已更新，请重新选择。")
            return

        self.manual = deque(queued for queued in self.manual if queued.review_key != key)
        active = self.active.get(self.engine)
        if active and active[0].review_key == key:
            active[1].set()
        self.review_update(job, "selected")

    def review_update(self, job, status, text="", *, restart_recommended=False):
        if job.generation != self.generation or job.engine != self.engine or self.article_index < 0:
            return
        source = self.source(job.block, article_index=job.article)
        if not source:
            return
        current = self.store.translation(job.review_key)
        versions = self.store.translation_versions(job.review_key)
        article = self.articles[self.article_index][1]
        for index, block in enumerate(article["blocks"]):
            if block["text"] != source or block["kind"] == "rule":
                continue
            if status == "selected":
                self.translation_update(self.job(index), "done", current)
            self.send(
                "translation-review", engine=job.engine, article=self.article_index, block=index,
                source=source, status=status, text=text, current=current,
                restartRecommended=restart_recommended, **versions,
            )

    def request_hy_restart(self):
        if self.closed or self.hy_restart_cancel is not None:
            return
        if self.engine != "hy":
            self.send("hy-service", state="idle", text="")
            return
        cancel = self.hy_restart_cancel = threading.Event()
        self.send("hy-service", state="restarting", text="正在重启 Hy-MT2 并等待模型加载…")
        self.interrupt_hy_translations()
        try:
            threading.Thread(target=self.run_hy_restart, args=(cancel,), daemon=True).start()
        except RuntimeError:
            logging.exception("Could not start Hy-MT2 restart worker")
            self.finish_hy_restart(cancel, "无法启动 Hy-MT2 重启任务，请重试。")

    def interrupt_hy_translations(self):
        active = self.active.pop("hy", None)
        interrupted = list(self.manual)
        self.manual.clear()
        if active is not None:
            job, cancel = active
            cancel.set()
            interrupted.append(job)
        interrupted.extend(
            TranslationJob(self.generation, -1, -1, "hy", section) for section in self.section_queue
        )
        self.section_queue.clear()
        self.cancel_title_batch("已停止标题翻译，保留已译标题。")
        self.cancel_auto_retries(notify=True)
        self.visible.clear()
        for job in interrupted:
            if job.review_key is not None:
                self.review_update(job, "error", "Hy-MT2 重启中断了这次重译，可再次重译。")
            elif job.section is not None:
                self.translation_update(job, "error", "Hy-MT2 重启中断了栏目翻译，可再次重试。")
            else:
                self.translation_update(job, "idle")

    def run_hy_restart(self, cancel):
        try:
            restart_hy(cancelled=cancel.is_set)
        except TranslationError as exc:
            GLib.idle_add(self.finish_hy_restart, cancel, str(exc))
        except Exception:
            logging.exception("Could not restart Hy-MT2")
            GLib.idle_add(self.finish_hy_restart, cancel, "无法重启 Hy-MT2，请检查本机服务后重试。")
        else:
            GLib.idle_add(self.finish_hy_restart, cancel)

    def finish_hy_restart(self, cancel, error=""):
        if self.closed or self.hy_restart_cancel is not cancel or cancel.is_set():
            return
        self.hy_restart_cancel = None
        if self.engine == "hy":
            self.visible.clear()
            if not error:
                self.reset_failed_translations()
        if error:
            self.send("hy-service", state="error", text=error)
        else:
            self.send("hy-service", state="ready", text="Hy-MT2 已重启，可以继续翻译。")

    def cancel_hy_restart(self):
        cancel, self.hy_restart_cancel = self.hy_restart_cancel, None
        if cancel is not None:
            cancel.set()

    def reset_failed_translations(self):
        self.auto_retry_attempts.clear()
        failed = list(self.failed)
        self.failed.clear()
        for article, block in failed:
            self.translation_update(TranslationJob(self.generation, article, block, self.engine), "idle")

    def set_auto_translation(self, enabled):
        if self.auto == enabled:
            return
        self.auto = enabled
        self.store.set_setting("auto", enabled)
        self.cancel_auto_retries(notify=not enabled)
        if enabled:
            self.visible.clear()
            self.reset_failed_translations()
        else:
            active = self.active.get(self.engine)
            if active:
                job, cancel = active
                if job.auto_epoch is not None and not self.title_batch_includes(job):
                    cancel.set()
                    self.translation_update(job, "idle")
        self.next_translation()

    def title_batch_includes(self, job):
        return self.title_batch is not None and job in self.title_batch.pending

    def cancel_auto_retry(self, job):
        scheduled = self.auto_retry_timers.pop(job, None)
        if scheduled is not None:
            GLib.source_remove(scheduled[0])

    def cancel_auto_retries(self, *, notify=False):
        self.auto_retry_epoch += 1
        for job in list(self.auto_retry_timers):
            self.cancel_auto_retry(job)
            error = self.failed.get((job.article, job.block))
            if notify and error is not None:
                self.translation_update(job, "error", error.text, restartRecommended=error.restart_recommended)

    def can_auto_retry(self, job):
        return (
            self.auto and not self.closed and not self.showing_cover
            and job.auto_epoch == self.auto_retry_epoch and self.is_current(job)
        )

    def schedule_auto_retry(self, job, retryable):
        if not retryable or not self.can_auto_retry(job) or self.title_batch_includes(job):
            return {}
        attempt = self.auto_retry_attempts.get(job, 0)
        if attempt >= len(AUTO_RETRY_DELAYS):
            return {"retryExhausted": True}
        delay = AUTO_RETRY_DELAYS[attempt]
        token = object()
        source = GLib.timeout_add(round(delay * 1000), self.release_auto_retry, job, token)
        self.auto_retry_timers[job] = (source, token)
        return {"retryIn": delay}

    def release_auto_retry(self, job, token):
        scheduled = self.auto_retry_timers.get(job)
        if scheduled is None or scheduled[1] is not token:
            return False
        del self.auto_retry_timers[job]
        if not self.can_auto_retry(job) or self.failed.pop((job.article, job.block), None) is None:
            return False
        self.auto_retry_attempts[job] = self.auto_retry_attempts.get(job, 0) + 1
        # Discard the previous report. An idle update asks the view to send its current viewport.
        self.visible = [block for block in self.visible if block != job.block]
        self.translation_update(job, "idle")
        return False

    def next_translation(self):
        if self.closed or self.engine in self.active or (self.engine == "hy" and self.hy_restart_cancel is not None):
            return
        while self.manual:
            job = self.manual.popleft()
            source = self.source(job.block)
            if source and self.is_current(job) and self.start_translation(job, source):
                return
        if self.auto and not self.showing_cover:
            for block_index in self.visible:
                source = self.source(block_index)
                if source and (self.article_index, block_index) not in self.failed:
                    if self.start_translation(self.job(block_index, automatic=True), source):
                        return
        while self.section_queue:
            section = self.section_queue.popleft()
            source = self.sections[section]["title"]
            job = TranslationJob(self.generation, -1, -1, self.engine, section)
            if self.start_translation(job, source):
                return
        batch = self.title_batch
        while batch is not None and batch.pending:
            job, source = next(iter(batch.pending.items()))
            batch.working = job
            if self.start_translation(job, source):
                return

    def start_translation(self, job, source):
        key = job.review_key
        if key is None:
            key = self.cache_key(source, job.engine, section=job.section is not None)
            value = self.store.translation(key)
            if value:
                self.complete_translation(job, "done", value)
                return False
        cancel = threading.Event()
        self.active[job.engine] = (job, cancel)
        if job.review_key is None:
            self.translation_update(job, "pending")
        threading.Thread(target=self.run_translation, args=(job, key, source, cancel), daemon=True).start()
        return True

    def run_translation(self, job, key, source, cancel):
        last_sent = 0.0

        def on_delta(value):
            nonlocal last_sent
            now = time.monotonic()
            if not cancel.is_set() and now - last_sent >= 0.10:
                last_sent = now
                GLib.idle_add(self.translation_partial, job, cancel, value)

        try:
            callback = None if job.review_key is not None else on_delta
            if job.engine == "hy":
                result = translate_hy(
                    source, callback, cancelled=cancel.is_set,
                    short_title=job.section is not None or job.block == -2,
                )
            else:
                result = translate(source, callback)
        except TranslationError as exc:
            GLib.idle_add(
                self.translation_finished, job, key, cancel, "", str(exc), exc.retryable, exc.restart_recommended,
            )
        except Exception:
            logging.exception("Could not translate block")
            GLib.idle_add(self.translation_finished, job, key, cancel, "", "翻译失败，请重试。")
        else:
            GLib.idle_add(self.translation_finished, job, key, cancel, result, "")

    def translation_partial(self, job, cancel, value):
        if not cancel.is_set() and self.active.get(job.engine) == (job, cancel):
            self.translation_update(job, "partial", value)

    def translation_update(self, job, status, text="", **fields):
        if job.generation != self.generation or job.engine != self.engine:
            return
        if job.section is not None:
            if status != "partial":
                self.send(
                    "section-translation", engine=job.engine, section=job.section,
                    title=self.sections[job.section]["title"], status=status, text=text,
                )
            return
        if job.block == -2 and status in {"idle", "pending", "done", "error"}:
            self.send(
                "title-translation", engine=job.engine, article=job.article,
                title=self.articles[job.article][1]["title"], status=status, text=text,
            )
        if job.article == self.article_index:
            self.send(
                "translation", engine=job.engine, article=job.article, block=job.block,
                status=status, text=text, **fields,
            )

    def complete_translation(self, job, status, text, **fields):
        batch = self.title_batch
        source = batch.pending.get(job) if batch is not None else None
        targets = [job] if source is None else [
            candidate for candidate, value in batch.pending.items()
            if value == source and (candidate.section is None) == (job.section is None)
        ]
        for target in targets:
            if target.generation == self.generation and target.section is None:
                location = (target.article, target.block)
                if status == "error":
                    self.failed[location] = TranslationFailure(text, fields.get("restartRecommended", False))
                else:
                    self.failed.pop(location, None)
            options = fields if target == job else {"restartRecommended": fields.get("restartRecommended", False)}
            self.translation_update(target, status, text, **options)
        if source is None:
            return
        for target in targets:
            del batch.pending[target]
        if batch.working == job:
            batch.working = None
        if status == "done":
            batch.completed += len(targets)
        else:
            batch.failed += len(targets)
        self.report_title_batch()

    def translation_finished(self, job, key, cancel, result, error, retryable=False, restart_recommended=False):
        if self.closed:
            return
        if self.active.get(job.engine) != (job, cancel):
            return
        job, _ = self.active.pop(job.engine)
        if job.review_key is not None:
            if not cancel.is_set():
                if not result:
                    self.review_update(
                        job, "error", error or "重新翻译失败，请重试。", restart_recommended=restart_recommended,
                    )
                elif self.store.set_candidate(key, result):
                    self.review_update(job, "ready")
                else:
                    self.review_update(job, "same", "这次与当前译文相同。")
        elif result:
            self.store.set_translation(key, result)
            if not cancel.is_set():
                self.complete_translation(job, "done", self.store.translation(key))
        elif not cancel.is_set():
            if (job.auto_epoch is not None and job.auto_epoch != self.auto_retry_epoch
                    and not self.title_batch_includes(job)):
                if self.is_current(job):
                    self.translation_update(job, "idle")
            else:
                self.complete_translation(
                    job, "error", error, restartRecommended=restart_recommended,
                    **self.schedule_auto_retry(job, retryable),
                )
        self.next_translation()


class ReaderApplication(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.window = None

    def do_activate(self):
        if self.window is None:
            try:
                store = ReaderStore()
            except StorageError as exc:
                dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR,
                    buttons=Gtk.ButtonsType.CLOSE, text="无法打开翻译存储")
                dialog.format_secondary_text(str(exc))
                dialog.run()
                dialog.destroy()
                self.quit()
                return
            self.window = ReaderWindow(self, store)
            self.window.connect("delete-event", self.window.on_delete_event)
            self.window.connect("destroy", self.on_close)
        self.window.show_all()
        self.window.present()

    def do_open(self, files, _count, _hint):
        self.do_activate()
        if self.window is not None:
            self.window.receive_paths([Path(path) for file in files if (path := file.get_path())])

    def on_close(self, _window):
        self.window.closed = True
        self.window.cancel_hy_restart()
        self.window.invalidate_translations()
        if self.window.chooser is not None:
            self.window.chooser.destroy()
        self.window.store.db.close()
        self.window = None


if __name__ == "__main__":
    import sys

    GLib.set_application_name(APP_NAME)
    raise SystemExit(ReaderApplication().run(sys.argv))
