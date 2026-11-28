#!/usr/bin/python3
"""Install Lingua for the current user; never alter reading data or MIME defaults."""

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent.parent
FILES = ("app.py", "epub.py", "storage.py", "translate.py", "reader.html", "Lingua.png")
SYSTEM_PYTHON = "/usr/bin/python3"


def atomic_write(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".lingua-install-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def desktop_argument(value):
    quoted = '"' + "".join("\\" + char if char in '\\"`$' else char for char in str(value)) + '"'
    return quoted.replace("\\", "\\\\").replace("%", "%%")


def check_dependencies():
    command = """
import gi
gi.require_version('Gtk', '3.0')
try:
    gi.require_version('WebKit2', '4.1')
except ValueError:
    gi.require_version('WebKit2', '4.0')
from gi.repository import Gtk, WebKit2
print('GTK 3 / WebKitGTK: OK')
"""
    try:
        result = subprocess.run([SYSTEM_PYTHON, "-c", command], capture_output=True, text=True)
    except OSError as error:
        raise RuntimeError(f"无法运行 {SYSTEM_PYTHON}：{error}") from error
    if result.returncode:
        raise RuntimeError("缺少 GTK/WebKitGTK 依赖。请先按 README 安装系统依赖。\n" + result.stderr.strip())
    print(result.stdout.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="仅检查系统 Python 和图形依赖")
    group.add_argument("--uninstall", action="store_true", help="卸载应用和启动入口，保留译文、设置与模型")
    args = parser.parse_args()
    if not args.uninstall:
        check_dependencies()
    if args.check:
        return
    if os.geteuid() == 0:
        raise RuntimeError("请以普通用户运行安装脚本，不要使用 sudo。")
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    if not data_home.is_absolute():
        raise RuntimeError("XDG_DATA_HOME 必须是绝对路径。")
    app = data_home / "issue-reader/app"
    launcher = data_home / "applications/local.issue.Reader.desktop"
    executable = home / ".local/bin/lingua"
    if any(char in str(data_home) + str(home) for char in "\n\r\t"):
        raise RuntimeError("安装路径不能包含换行符或制表符。")

    if args.uninstall:
        for path in [*(app / name for name in FILES), launcher, executable]:
            path.unlink(missing_ok=True)
        try:
            app.rmdir()
        except OSError:
            pass
        print("Lingua 已卸载。译文、阅读记录、存储位置设置和模型均保留。")
    else:
        for name in FILES:
            source = ROOT / "issue_reader" / name
            if not source.is_file():
                raise RuntimeError(f"源码文件不完整：{source}")
        for name in FILES:
            atomic_write(app / name, (ROOT / "issue_reader" / name).read_bytes())
        command = f'exec {shlex.quote(SYSTEM_PYTHON)} -B {shlex.quote(str(app / "app.py"))} "$@"\n'
        atomic_write(executable, ("#!/bin/sh\n" + command).encode(), 0o755)
        icon = str(app / "Lingua.png").replace("\\", "\\\\")
        desktop = f"""[Desktop Entry]
Type=Application
Name=Lingua
GenericName=双语 EPUB 阅读器
Comment=Beyond Words, Into Worlds
Exec={desktop_argument(SYSTEM_PYTHON)} -B {desktop_argument(app / 'app.py')} %F
Icon={icon}
Terminal=false
StartupNotify=true
Categories=Office;Viewer;
Keywords=Lingua;EPUB;English;Chinese;Translation;阅读;期刊;翻译;
MimeType=application/epub+zip;
"""
        atomic_write(launcher, desktop.encode())
        print(f"Lingua 已安装：{app}")
        print(f"从应用菜单打开 Lingua，或运行：{executable}")
    if shutil.which("update-desktop-database") and launcher.parent.is_dir():
        subprocess.run(["update-desktop-database", str(launcher.parent)], check=False)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error))
