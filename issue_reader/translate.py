"""Translate text with the local Argos and Hy-MT2 models."""

import http.client
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from functools import cache
from pathlib import Path
from threading import Lock


MODEL = "Argos 英译中（1.9）"
CACHE_VERSION = 3
HY_MODEL = "Hy-MT2-7B"
HY_CACHE_VERSION = 1

_DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "issue-reader"
_MODEL_DIR = _DATA_DIR / "model" / "translate-en_zh-1_9"
_ENGINE_LOCK = Lock()
_HAN = r"\u3400-\u4dbf\u4e00-\u9fff"
_CHINESE = re.compile(f"[{_HAN}]")
_PUNCTUATION = re.compile(rf"(?<=[{_HAN}])[,.!?;:]|[,.!?;:](?=\s*[{_HAN}])")
_CHINESE_MARKS = str.maketrans(",.!?;:", "，。！？；：")
_ENGLISH_WORD = re.compile(r"[A-Za-z]+")
_CURRENCY_AMOUNT = re.compile(
    r"(?<![A-Za-z])(US\$|A\$|C\$|HK\$|NZ\$|S\$|[$£€])(\d+(?:,\d{3})*(?:\.\d+)?)(trn|bn|m)\b"
)
_CURRENCIES = {
    "$": "dollars",
    "US$": "US dollars",
    "A$": "Australian dollars",
    "C$": "Canadian dollars",
    "HK$": "Hong Kong dollars",
    "NZ$": "New Zealand dollars",
    "S$": "Singapore dollars",
    "£": "pounds sterling",
    "€": "euros",
}
_AMOUNT_SCALES = {"m": "million", "bn": "billion", "trn": "trillion"}
_HY_HOST = "127.0.0.1"
_HY_PORT = 8089
_HY_SERVICE = "hy-mt2.service"
_HY_ALIAS = "hy-mt2-7b"
_HY_RESTART_PROPERTIES = "LoadState,ActiveState,MainPID,InvocationID,ExecMainStartTimestampMonotonic,Job"
_HY_RESTART_TIMEOUT = 90
_HY_PROMPT = "将以下文本翻译为简体中文，注意只需要输出翻译后的结果，不要额外解释：\n\n"
_HY_OUTPUT_LABEL = re.compile(r"^(?:简体中文译文|中文译文|译文|翻译)\s*[:：]\s*")
_HY_ACRONYM = re.compile(r"[A-Z][A-Z0-9&./+-]{0,7}")
# A long run or a short ASCII cycle is much less likely to be prose than a repeated word.
_HY_REPETITIVE_RUN = re.compile(r"(?P<char>\S)(?P=char){47,}|(?P<unit>[!-~]{2,4})(?P=unit){31,}")


class TranslationError(Exception):
    """A translation problem with a message suitable for the reader UI."""

    def __init__(self, *args: object, retryable: bool = False, restart_recommended: bool = False):
        super().__init__(*args)
        self.retryable = retryable
        self.restart_recommended = restart_recommended


def _expand_currency_amount(match: re.Match[str]) -> str:
    currency, amount, scale = match.groups()
    return f"{amount} {_AMOUNT_SCALES[scale]} {_CURRENCIES[currency]}"


class _OfflineTranslator:
    def __init__(self) -> None:
        if not (_MODEL_DIR / "model" / "model.bin").is_file():
            raise TranslationError("本地英译中模型尚未安装。")

        # Keep these wheels isolated from the system Python installation used by GTK.
        wheel_dir = str(_DATA_DIR / "python")
        if wheel_dir not in sys.path:
            sys.path.append(wheel_dir)

        try:
            import ctranslate2
            import opencc
            import pysbd
            import sentencepiece

            self.model = ctranslate2.Translator(
                str(_MODEL_DIR / "model"), device="cpu", compute_type="int8", intra_threads=4
            )
            self.tokenizer = sentencepiece.SentencePieceProcessor(
                model_file=str(_MODEL_DIR / "sentencepiece.model")
            )
            self.splitter = pysbd.Segmenter(language="en", clean=False)
            self.simplifier = opencc.OpenCC("t2s.json")
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            raise TranslationError("本地英译中模型无法加载。") from exc

    def paragraph(self, source: str) -> str:
        sentences = self.splitter.segment(_CURRENCY_AMOUNT.sub(_expand_currency_amount, source))
        tokenized = self.tokenizer.encode(sentences, out_type=str)
        results = self.model.translate_batch(
            tokenized,
            beam_size=4,
            length_penalty=0.2,
            replace_unknowns=True,
            max_batch_size=512,
            batch_type="tokens",
            max_input_length=0,
            max_decoding_length=512,
        )
        parts = [
            self.tokenizer.decode_pieces(result.hypotheses[0]).replace("▁", " ").strip()
            for result in results
        ]
        translated = self.simplifier.convert("".join(parts))
        return _PUNCTUATION.sub(lambda match: match[0].translate(_CHINESE_MARKS), translated)


@cache
def _engine() -> _OfflineTranslator:
    return _OfflineTranslator()


def translate(text: str, on_delta: Callable[[str], None] | None = None) -> str:
    """Return a Simplified Chinese translation, reporting progress by paragraph."""
    parts = []
    for line in text.strip().splitlines():
        source = line.strip()
        translated = source
        if any(character.isalpha() for character in source):
            try:
                with _ENGINE_LOCK:
                    translated = _engine().paragraph(source)
            except (OSError, RuntimeError, ValueError) as exc:
                raise TranslationError("本地模型翻译时遇到错误，请分段重试。") from exc

            if not translated or (
                len(_ENGLISH_WORD.findall(source)) >= 3 and not _CHINESE.search(translated)
            ):
                raise TranslationError("本地模型没有生成有效的中文译文。")

        parts.append(translated)
        if translated and on_delta is not None:
            on_delta("\n".join(parts))

    return "\n".join(parts)


def _check_cancelled(cancelled: Callable[[], bool] | None, message: str = "本次翻译已取消。") -> None:
    if cancelled is not None and cancelled():
        raise TranslationError(message)


def _hy_health() -> bool:
    # Connect directly so proxy settings cannot send source text off the machine.
    with closing(http.client.HTTPConnection(_HY_HOST, _HY_PORT, timeout=1)) as connection:
        try:
            connection.request("GET", "/health")
            with connection.getresponse() as response:
                return response.status == 200
        except (OSError, http.client.HTTPException):
            return False


def _hy_service(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["/usr/bin/systemctl", "--user", *args, _HY_SERVICE],
            capture_output=True,
            text=True,
            timeout=4,
        )
    except subprocess.TimeoutExpired as exc:
        raise TranslationError("本机 Hy-MT2 服务管理响应超时，请稍后重试。", retryable=True) from exc
    except OSError as exc:
        raise TranslationError("无法连接本机 Hy-MT2 服务，请稍后重试。") from exc


def _hy_service_state(properties: str) -> dict[str, str]:
    result = _hy_service("show", f"--property={properties}")
    state = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if state.get("LoadState") == "not-found":
        raise TranslationError("本机未找到 Hy-MT2 翻译服务。请先安装 hy-mt2.service 用户服务。")
    if result.returncode or state.get("LoadState") != "loaded":
        raise TranslationError("无法读取 Hy-MT2 服务状态。请检查本机用户服务配置后重试。")
    return state


def _ensure_hy_ready(cancelled: Callable[[], bool] | None) -> None:
    _check_cancelled(cancelled)
    if _hy_health():
        return

    state = _hy_service_state("LoadState,ActiveState")
    _check_cancelled(cancelled)
    if state.get("ActiveState") == "inactive":
        if _hy_service("start", "--no-block").returncode:
            raise TranslationError("无法启动本机 Hy-MT2 翻译服务，请稍后重试。")
    elif state.get("ActiveState") == "deactivating":
        raise TranslationError("本机 Hy-MT2 翻译服务正在停止，请稍后重试。", retryable=True)
    elif state.get("ActiveState") not in {"active", "activating", "reloading"}:
        raise TranslationError("本机 Hy-MT2 翻译服务暂时不可用，请稍后重试。")

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        _check_cancelled(cancelled)
        if _hy_health():
            return
        time.sleep(0.25)
    raise TranslationError("Hy-MT2 模型加载超时，请稍后重试。", retryable=True)


def _hy_invocation(state: dict[str, str]) -> tuple[str, str, str]:
    return (
        state.get("MainPID", ""),
        state.get("InvocationID", ""),
        state.get("ExecMainStartTimestampMonotonic", ""),
    )


def restart_hy(cancelled: Callable[[], bool] | None = None) -> None:
    """Restart the installed user service and wait for a new active, healthy process."""
    _check_cancelled(cancelled, "已取消重启 Hy-MT2 服务。")
    before = _hy_service_state(_HY_RESTART_PROPERTIES)
    old_pid, old_invocation, old_started = _hy_invocation(before)
    _check_cancelled(cancelled, "已取消重启 Hy-MT2 服务。")
    if _hy_service("restart", "--no-block").returncode:
        raise TranslationError("无法重启 Hy-MT2 服务。请检查本机服务状态后重试。")

    deadline = time.monotonic() + _HY_RESTART_TIMEOUT
    while time.monotonic() < deadline:
        _check_cancelled(cancelled, "已取消等待 Hy-MT2 服务重启。")
        state = _hy_service_state(_HY_RESTART_PROPERTIES)
        active = state.get("ActiveState")
        job_pending = state.get("Job") not in {None, "", "0"}
        if active == "failed" and not job_pending:
            raise TranslationError("Hy-MT2 服务重启失败。请检查本机服务日志后重试。")

        current = _hy_invocation(state)
        pid, invocation, started = current
        new_invocation = (
            (old_pid.isdecimal() and pid != old_pid)
            or (old_invocation and invocation and invocation != old_invocation)
            or (started.isdecimal() and old_started.isdecimal() and int(started) > int(old_started))
        )
        # The previous process may still serve /health while systemd is stopping it.
        if active == "active" and not job_pending and pid.isdecimal() and int(pid) > 0 and new_invocation:
            if _hy_health():
                _check_cancelled(cancelled, "已取消等待 Hy-MT2 服务重启。")
                ready = _hy_service_state(_HY_RESTART_PROPERTIES)
                if (
                    ready.get("ActiveState") == "active"
                    and ready.get("Job") in {None, "", "0"}
                    and _hy_invocation(ready) == current
                ):
                    _check_cancelled(cancelled, "已取消等待 Hy-MT2 服务重启。")
                    return
        time.sleep(0.25)
    raise TranslationError("等待 Hy-MT2 服务重启超时。请检查本机服务状态和日志后重试。")


def translate_hy(
    text: str,
    on_delta: Callable[[str], None] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
    short_title: bool = False,
) -> str:
    """Return a local Hy-MT2 translation and report the accumulated Chinese text."""
    _check_cancelled(cancelled)
    source = text.strip()
    if not any(character.isalpha() for character in source):
        if source and on_delta is not None:
            on_delta(source)
        return source

    _ensure_hy_ready(cancelled)
    _check_cancelled(cancelled)
    body = json.dumps(
        {
            "model": _HY_ALIAS,
            "messages": [{"role": "user", "content": _HY_PROMPT + source}],
            "temperature": 0.7,
            "top_p": 0.6,
            "top_k": 20,
            "min_p": 0,
            "repeat_penalty": 1.05,
            "max_tokens": 96 if short_title else 2048,
            "stream": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    validate_chinese = short_title or len(_ENGLISH_WORD.findall(source)) >= 3
    unchanged_acronym = short_title and _HY_ACRONYM.fullmatch(source) is not None
    source_compact = "".join(source.split())
    raw = ""
    displayed = ""
    finished = False
    with closing(http.client.HTTPConnection(_HY_HOST, _HY_PORT, timeout=60)) as connection:
        try:
            connection.request(
                "POST", "/v1/chat/completions", body, {"Content-Type": "application/json"}
            )
            with connection.getresponse() as response:
                if response.status == 400:
                    raise TranslationError("Hy-MT2 无法处理这段文字，请尝试分段翻译。")
                if 500 <= response.status < 600:
                    raise TranslationError("Hy-MT2 翻译服务暂时不可用，请稍后重试。", retryable=True)
                if response.status != 200:
                    raise TranslationError("Hy-MT2 服务拒绝了翻译请求，请检查模型和服务配置。")

                for line in response:
                    _check_cancelled(cancelled)
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    event = json.loads(data)
                    error = event.get("error")
                    if error:
                        code = error.get("code") if isinstance(error, dict) else None
                        raise TranslationError(
                            "Hy-MT2 翻译遇到错误，请重试。",
                            retryable=type(code) is int and 500 <= code < 600,
                        )

                    for choice in event.get("choices", []):
                        fragment = choice.get("delta", {}).get("content")
                        if fragment is not None and not isinstance(fragment, str):
                            raise ValueError("Invalid response text")
                        if fragment:
                            raw += fragment
                            if any(run[0] not in source_compact for run in _HY_REPETITIVE_RUN.finditer(raw)):
                                raise TranslationError(
                                    "Hy-MT2 返回了异常的重复内容。请重启本地翻译服务后重试。",
                                    restart_recommended=True,
                                )
                        finish_reason = choice.get("finish_reason")
                        if finish_reason == "length":
                            if short_title:
                                raise TranslationError("Hy-MT2 未能生成简短的栏目译名，请重试。")
                            raise TranslationError("译文超过 Hy-MT2 的输出上限，请分段翻译。")
                        finished = finished or finish_reason == "stop"
                    current = _HY_OUTPUT_LABEL.sub("", raw.strip()).strip()
                    if current and current != displayed and (
                        not validate_chinese or _CHINESE.search(current)
                    ):
                        if on_delta is not None:
                            on_delta(current)
                        displayed = current
        except TimeoutError as exc:
            raise TranslationError("Hy-MT2 翻译响应超时，请重试。", retryable=True) from exc
        except (OSError, http.client.IncompleteRead) as exc:
            raise TranslationError("与本机 Hy-MT2 服务的连接中断，请重试。", retryable=True) from exc
        except (http.client.HTTPException, AttributeError, TypeError, ValueError) as exc:
            raise TranslationError("Hy-MT2 返回的译文格式异常，请重试。") from exc

    _check_cancelled(cancelled)
    if not finished:
        raise TranslationError("Hy-MT2 未完成这段翻译，请重试。")
    translated = _HY_OUTPUT_LABEL.sub("", raw.strip()).strip()
    if unchanged_acronym and translated == source:
        if on_delta is not None:
            on_delta(translated)
        return translated
    if not translated or (validate_chinese and not _CHINESE.search(translated)):
        raise TranslationError("Hy-MT2 没有生成有效的中文译文。")
    return translated
