import http.client
import json
import subprocess
import unittest
from threading import Event
from unittest.mock import MagicMock, patch

from issue_reader import translate as engines


def frame(content=None, finish_reason=None):
    delta = {} if content is None else {"content": content}
    event = {"choices": [{"delta": delta, "finish_reason": finish_reason}]}
    return b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n"


class HyTranslationTests(unittest.TestCase):
    def setUp(self):
        ready = patch.object(engines, "_ensure_hy_ready")
        ready.start()
        self.addCleanup(ready.stop)

    def translate(self, stream, *, status=200, request_error=None, source="The library is open today.", **options):
        connection = MagicMock()
        connection.request.side_effect = request_error
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = status
        response.__iter__.return_value = iter(stream)
        with patch.object(engines.http.client, "HTTPConnection", return_value=connection):
            try:
                return engines.translate_hy(source, **options)
            finally:
                connection.close.assert_called_once()

    def test_repeated_output_stops_before_waiting_for_finish(self):
        def stream():
            for _ in range(3):
                yield frame("3" * 16)
            self.fail("the client kept reading after a long repetitive run")

        updates = []
        with self.assertRaisesRegex(engines.TranslationError, "重启本地翻译服务") as error:
            self.translate(stream(), on_delta=updates.append)
        self.assertFalse(error.exception.retryable)
        self.assertEqual(updates, [])

    def test_repetition_in_final_length_frame_is_not_reported_as_long_input(self):
        with self.assertRaisesRegex(engines.TranslationError, "重复内容") as error:
            self.translate([frame("3" * 96, "length")], short_title=True)
        self.assertFalse(error.exception.retryable)

    def test_repeated_ascii_motif_after_valid_chinese_is_rejected(self):
        stream = [frame("图书馆今天开放。"), frame("+3" * 20), frame("+3" * 12)]
        with self.assertRaisesRegex(engines.TranslationError, "重复内容") as error:
            self.translate(stream)
        self.assertFalse(error.exception.retryable)

    def test_varied_output_and_source_number_are_preserved(self):
        number = "3" * 64
        source = f"The reference number is {' '.join(number)}, and the visits rose from 222 to 226."
        translated = f"参考编号为{number}，到访人数从222增至226。"
        parts = [frame("参考编号为"), frame(number), frame("，到访人数从222增至226。", "stop"), b"data: [DONE]\n"]
        updates = []

        self.assertEqual(self.translate(parts, source=source, on_delta=updates.append), translated)
        self.assertEqual(updates, ["参考编号为", f"参考编号为{number}", translated])

    def test_cancellation_keeps_partial_callback_and_does_not_retry(self):
        cancelled = Event()
        updates = []

        def on_delta(value):
            updates.append(value)
            cancelled.set()

        with self.assertRaisesRegex(engines.TranslationError, "已取消") as error:
            self.translate(
                [frame("图书馆"), frame("今天开放。", "stop")],
                on_delta=on_delta, cancelled=cancelled.is_set,
            )
        self.assertEqual(updates, ["图书馆"])
        self.assertFalse(error.exception.retryable)

    def test_transport_and_server_failures_are_retryable(self):
        for status in (500, 503):
            with self.subTest(status=status), self.assertRaises(engines.TranslationError) as error:
                self.translate([], status=status)
            self.assertTrue(error.exception.retryable)
        for fault in (TimeoutError(), ConnectionRefusedError(), http.client.IncompleteRead(b"")):
            with self.subTest(fault=type(fault).__name__), self.assertRaises(engines.TranslationError) as error:
                self.translate([], request_error=fault)
            self.assertTrue(error.exception.retryable)

    def test_invalid_responses_are_not_retryable(self):
        cases = [
            (400, [], "分段"),
            (404, [], "服务配置"),
            (200, [b"data: {\n"], "格式异常"),
            (200, [frame(0)], "格式异常"),
            (200, [frame("图书馆", "length")], "输出上限"),
            (200, [frame("No Chinese here.", "stop")], "有效的中文译文"),
            (200, [frame("图书馆")], "未完成"),
        ]
        for status, stream, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(engines.TranslationError, message) as error:
                self.translate(stream, status=status)
            self.assertFalse(error.exception.retryable)


class HyReadinessTests(unittest.TestCase):
    def test_model_load_timeout_can_be_retried(self):
        activating = subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=activating\n")
        with patch.object(engines, "_hy_health", return_value=False), patch.object(
            engines, "_hy_service", return_value=activating,
        ), patch.object(engines.time, "monotonic", side_effect=[0, 46]):
            with self.assertRaisesRegex(engines.TranslationError, "加载超时") as error:
                engines._ensure_hy_ready(None)
        self.assertTrue(error.exception.retryable)

    def test_missing_service_is_not_retryable(self):
        missing = subprocess.CompletedProcess([], 1, "LoadState=not-found\n")
        with patch.object(engines, "_hy_health", return_value=False), patch.object(
            engines, "_hy_service", return_value=missing,
        ):
            with self.assertRaisesRegex(engines.TranslationError, "未找到") as error:
                engines._ensure_hy_ready(None)
        self.assertFalse(error.exception.retryable)


if __name__ == "__main__":
    unittest.main()
