#!/usr/bin/env python3
"""Build a rootless, reproducible Lingua binary Debian package."""

import argparse
import gzip
import hashlib
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "lingua-reader"
DEFAULT_VERSION = "0.1.0~beta2"
FALLBACK_EPOCH = 1_795_837_632
MAINTAINER = "mubai670 <246828276+mubai670@users.noreply.github.com>"
HOMEPAGE = "https://github.com/mubai670/Lingua"
DEPENDENCIES = (
    "python3 (>= 3.10), python3-gi, python3-gi-cairo, gir1.2-gtk-3.0, "
    "gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0"
)
APP_DIRECTORY = Path("usr/share/lingua")
DOC_DIRECTORY = Path("usr/share/doc") / PACKAGE
APP_FILES = ("app.py", "epub.py", "storage.py", "translate.py", "reader.html", "Lingua.png")
ASSETS = (
    *((f"issue_reader/{name}", APP_DIRECTORY / name, 0o644) for name in APP_FILES),
    ("packaging/debian/lingua", Path("usr/bin/lingua"), 0o755),
    (
        "packaging/debian/local.issue.Reader.desktop",
        Path("usr/share/applications/local.issue.Reader.desktop"),
        0o644,
    ),
    ("LICENSE", DOC_DIRECTORY / "copyright", 0o644),
    ("scripts/setup-argos.py", APP_DIRECTORY / "tools/setup-argos.py", 0o644),
    ("scripts/requirements-argos.txt", APP_DIRECTORY / "tools/requirements-argos.txt", 0o644),
    ("examples/hy-mt2.service", DOC_DIRECTORY / "examples/hy-mt2.service", 0o644),
)


def package_version(value=None):
    if value is None:
        version_file = ROOT / "VERSION"
        value = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else DEFAULT_VERSION
    if re.fullmatch(r"[0-9][A-Za-z0-9.+~]*(?:-[A-Za-z0-9.+~]+)?", value) is None:
        raise ValueError("Invalid Debian version. Use a value such as 0.1.0~beta1 or 0.1.0-1.")
    return value


def source_epoch(value=None):
    if value is None:
        value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is None:
        try:
            value = subprocess.check_output(
                ["git", "-C", str(ROOT), "log", "-1", "--format=%ct"],
                stderr=subprocess.DEVNULL, text=True,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            value = FALLBACK_EPOCH
    if re.fullmatch(r"[0-9]+", str(value)) is None or int(value) > 0xFFFFFFFF:
        raise ValueError("SOURCE_DATE_EPOCH must be a nonnegative Unix timestamp in the 32-bit range.")
    return int(value)


def asset(relative):
    path = ROOT / relative
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(ROOT):
        raise ValueError(f"A required package input is missing or is not a regular source file: {relative}")
    return path.read_bytes()


def write_file(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def stage_package(tree, version, epoch):
    for source, target, mode in ASSETS:
        write_file(tree / target, asset(source), mode)

    guide = asset("docs/translation-engines.md").decode("utf-8")
    guide = (
        guide.replace("从仓库根目录运行安装脚本", "运行随应用安装的脚本")
        .replace("scripts/setup-argos.py", f"/{APP_DIRECTORY}/tools/setup-argos.py")
        .replace("scripts/requirements-argos.txt", f"/{APP_DIRECTORY}/tools/requirements-argos.txt")
        .replace("examples/hy-mt2.service", f"/{DOC_DIRECTORY}/examples/hy-mt2.service")
    )
    write_file(tree / DOC_DIRECTORY / "translation-engines.md", guide.encode("utf-8"))

    date = format_datetime(datetime.fromtimestamp(epoch, timezone.utc))
    changelog = (
        f"{PACKAGE} ({version}) unstable; urgency=medium\n\n"
        "  * Recover automatic translation after transient failures and detect repetitive model output.\n\n"
        f" -- {MAINTAINER}  {date}\n"
    )
    write_file(tree / DOC_DIRECTORY / "changelog.gz", gzip.compress(changelog.encode(), mtime=0))

    files = sorted(path for path in tree.rglob("*") if path.is_file())
    size = (sum(path.stat().st_size for path in files) + 1023) // 1024
    checksums = "".join(
        f"{hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()}  {path.relative_to(tree)}\n"
        for path in files
    )
    write_file(tree / "DEBIAN/md5sums", checksums.encode())

    control = f"""Package: {PACKAGE}
Version: {version}
Section: text
Priority: optional
Architecture: all
Maintainer: {MAINTAINER}
Installed-Size: {size}
Depends: {DEPENDENCIES}
Homepage: {HOMEPAGE}
Description: bilingual EPUB reader for Linux
 Read English EPUB files with Simplified Chinese translations next to the
 source text. Optional offline translation engines are installed separately.
"""
    write_file(tree / "DEBIAN/control", control.encode())

    for path in [tree, *tree.rglob("*")]:
        if path.is_dir():
            path.chmod(0o755)
        os.utime(path, (epoch, epoch))


def build_package(output_dir, version=None, epoch=None):
    version = package_version(version)
    epoch = source_epoch(epoch)
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    asset_version = version.replace("~", "-")
    destination = output_dir / f"{PACKAGE}_{asset_version}_all.deb"
    if destination.is_symlink():
        raise ValueError(f"The output package may not be a symbolic link: {destination}")

    with tempfile.TemporaryDirectory(prefix=".lingua-deb-", dir=output_dir) as folder:
        stage = Path(folder)
        tree, archive = stage / PACKAGE, stage / destination.name
        stage_package(tree, version, epoch)
        subprocess.run(
            [
                "dpkg-deb", "--root-owner-group", "--uniform-compression", "-Zxz", "-z6",
                "--build", str(tree), str(archive),
            ],
            env={**os.environ, "SOURCE_DATE_EPOCH": str(epoch), "DPKG_DEB_THREADS_MAX": "1", "LC_ALL": "C"},
            check=True,
        )
        archive.chmod(0o644)
        os.replace(archive, destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist", help="artifact directory (default: dist/)")
    parser.add_argument("--version", help="override VERSION or the built-in beta version")
    args = parser.parse_args()
    try:
        print(build_package(args.output_dir, args.version))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Unable to build the Debian package: {exc}\n")


if __name__ == "__main__":
    main()
