#!/usr/bin/env python3
"""Install Lingua's Argos English-to-Chinese model in user data directories."""

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from urllib.request import urlopen


INDEX_URL = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
MODEL_CODE = "translate-en_zh"
MODEL_VERSION = "1.9"
MODEL_ROOT = "translate-en_zh-1_9"
MODEL_SHA256 = "433e7c4f034d87fbe2353161e05f18646d7999452f801a4e1f0378522b9850ab"
MODEL_BYTES = 70_743_021
MODEL_FILES = (
    "metadata.json",
    "README.md",
    "sentencepiece.model",
    "model/model.bin",
    "model/config.json",
    "model/shared_vocabulary.json",
)
REQUIREMENTS = Path(__file__).resolve().with_name("requirements-argos.txt")


class SetupError(Exception):
    pass


def download_model(destination):
    with urlopen(INDEX_URL, timeout=30) as response:
        entries = json.load(response)
    for entry in entries:
        if entry.get("code") == MODEL_CODE and entry.get("package_version") == MODEL_VERSION:
            for link in entry.get("links", []):
                url = urlsplit(link)
                if url.scheme == "https" and url.hostname == "argos-net.com":
                    with urlopen(link, timeout=60) as response, destination.open("xb") as target:
                        remaining = MODEL_BYTES + 1
                        while remaining and (chunk := response.read(min(remaining, 1024 * 1024))):
                            target.write(chunk)
                            remaining -= len(chunk)
                    return
    raise SetupError("Argos 官方索引中找不到英译中 1.9 的下载地址。")


def verify_archive(archive):
    if os.fstat(archive.fileno()).st_size != MODEL_BYTES:
        raise SetupError("语言包大小不匹配，请重新下载官方英译中 1.9 语言包。")
    digest = hashlib.sha256()
    while chunk := archive.read(1024 * 1024):
        digest.update(chunk)
    if digest.hexdigest() != MODEL_SHA256:
        raise SetupError("语言包 SHA-256 校验失败，请重新下载官方英译中 1.9 语言包。")
    archive.seek(0)


def extract_model(archive, destination):
    """Extract only the regular files needed by the reader, plus model provenance."""
    with zipfile.ZipFile(archive) as package:
        members = package.namelist()
        if len(members) != len(set(members)):
            raise SetupError("语言包包含重复文件名。")
        for name in members:
            parts = PurePosixPath(name).parts
            if not parts or parts[0] != MODEL_ROOT or ".." in parts or "\\" in name:
                raise SetupError("语言包包含无效的文件路径。")
        for filename in MODEL_FILES:
            try:
                member = package.getinfo(f"{MODEL_ROOT}/{filename}")
            except KeyError as exc:
                raise SetupError(f"语言包缺少 {filename}。") from exc
            kind = stat.S_IFMT(member.external_attr >> 16)
            if member.is_dir() or kind not in {0, stat.S_IFREG}:
                raise SetupError(f"语言包中的 {filename} 不是普通文件。")
            output = destination / filename
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with package.open(member) as source, output.open("xb") as target:
                shutil.copyfileobj(source, target)


def directory_exists(path):
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise SetupError(f"安装路径必须是普通目录：{path}")
    return path.is_dir()


def publish_directory(source, destination):
    # Linux exposes a no-replace rename for directories through libc.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise SetupError("系统无法安全发布安装目录。") from exc
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    current_directory, no_replace = -100, 1
    if rename(current_directory, os.fsencode(source), current_directory, os.fsencode(destination), no_replace):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def install_python(stage, wheelhouse):
    environment = stage / "venv"
    venv.EnvBuilder(with_pip=True).create(environment)
    destination = stage / "python"
    command = [
        str(environment / "bin" / "python"), "-m", "pip", "--isolated", "--disable-pip-version-check",
        "install", "--only-binary=:all:", "--target", str(destination), "-r", str(REQUIREMENTS),
    ]
    if wheelhouse is not None:
        command.extend(["--no-index", "--find-links", str(wheelhouse)])
    subprocess.run(command, check=True)
    return destination


def verify_installation(python_directory, model_directory):
    source = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import ctranslate2
import opencc
import pysbd
import sentencepiece

directory = Path(sys.argv[2])
translator = ctranslate2.Translator(str(directory / 'model'), device='cpu', compute_type='int8')
tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(directory / 'sentencepiece.model'))
text = pysbd.Segmenter(language='en', clean=False).segment('The economy is growing.')
result = translator.translate_batch(tokenizer.encode(text, out_type=str))
translation = opencc.OpenCC('t2s.json').convert(tokenizer.decode_pieces(result[0].hypotheses[0]))
if not any('\\u4e00' <= character <= '\\u9fff' for character in translation):
    raise RuntimeError('The sample did not translate into Chinese')
print('安装验证通过：', translation)
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", source, str(python_directory), str(model_directory)], check=True,
    )


def setup(data, archive=None, wheelhouse=None):
    model_parent = data / "model"
    model_directory = model_parent / MODEL_ROOT
    python_directory = data / "python"
    for parent in (data, model_parent):
        if not directory_exists(parent):
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    has_model = directory_exists(model_directory)
    has_python = directory_exists(python_directory)
    if has_model and not all((model_directory / filename).is_file() for filename in MODEL_FILES):
        raise SetupError(f"现有模型目录不完整。请先将它移到别处再重试：{model_directory}")
    with tempfile.TemporaryDirectory(prefix=".setup-argos-", dir=data) as temporary:
        stage = Path(temporary)
        staged_model = model_directory if has_model else stage / MODEL_ROOT
        staged_python = python_directory if has_python else None
        if not has_model:
            if archive is None:
                archive = stage / f"{MODEL_ROOT}.argosmodel"
                print("正在下载 Argos 英译中 1.9 语言包…", flush=True)
                download_model(archive)
            with archive.open("rb") as model_archive:
                verify_archive(model_archive)
                extract_model(model_archive, staged_model)
        if not has_python:
            print("正在安装 Argos 的 Python 依赖…", flush=True)
            staged_python = install_python(stage, wheelhouse)
        verify_installation(staged_python, staged_model)
        if not has_model:
            publish_directory(staged_model, model_directory)
        if not has_python:
            publish_directory(staged_python, python_directory)
    print(f"Argos 已可使用。模型位于 {model_directory}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="copy of the official .argosmodel archive")
    parser.add_argument("--wheelhouse", type=Path, help="local directory containing compatible Python wheels")
    args = parser.parse_args()
    if sys.version_info < (3, 10):
        parser.error("Lingua 需要 Python 3.10 或更新版本。")
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "issue-reader"
    try:
        setup(data, args.archive, args.wheelhouse)
    except (OSError, ValueError, SetupError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Argos 安装失败。\n{exc}\n")


if __name__ == "__main__":
    main()
