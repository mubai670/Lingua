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
        self.assertTrue(error.exception.restart_recommended)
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
            self.assertFalse(error.exception.restart_recommended)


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


class HyRestartTests(unittest.TestCase):
    @staticmethod
    def state(pid, invocation, *, active="active", job="", started="0"):
        return subprocess.CompletedProcess([], 0, (
            f"LoadState=loaded\nActiveState={active}\nMainPID={pid}\nInvocationID={invocation}\n"
            f"ExecMainStartTimestampMonotonic={started}\nJob={job}\n"
        ))

    def test_restart_waits_for_new_active_instance_and_uses_fixed_command(self):
        old = self.state(1200, "old", started="10")
        accepted = subprocess.CompletedProcess([], 0, "")
        stopping = self.state(1200, "old", active="deactivating", job="31", started="10")
        starting = self.state(1300, "new", active="activating", job="31", started="20")
        new = self.state(1300, "new", started="20")
        with (
            patch.object(engines.subprocess, "run", side_effect=[old, accepted, old, stopping, starting, new, new]) as systemctl,
            patch.object(engines, "_hy_health", return_value=True) as health,
            patch.object(engines.time, "sleep"),
        ):
            self.assertIsNone(engines.restart_hy())

        health.assert_called_once()
        calls = [call.args[0] for call in systemctl.call_args_list]
        self.assertEqual(calls[1], ["/usr/bin/systemctl", "--user", "restart", "--no-block", "hy-mt2.service"])
        self.assertEqual(len(calls), 7)
        self.assertTrue(all(command[-1] == "hy-mt2.service" for command in calls))
        self.assertTrue(all(not call.kwargs.get("shell") for call in systemctl.call_args_list))

    def test_restart_rechecks_invocation_after_health(self):
        old = self.state(1200, "old", started="10")
        accepted = subprocess.CompletedProcess([], 0, "")
        new = self.state(1300, "new", started="20")
        newer = self.state(1400, "newer", started="30")
        with (
            patch.object(engines, "_hy_service", side_effect=[old, accepted, new, newer, newer, newer]),
            patch.object(engines, "_hy_health", return_value=True) as health,
            patch.object(engines.time, "sleep"),
        ):
            self.assertIsNone(engines.restart_hy())
        self.assertEqual(health.call_count, 2)

    def test_stale_healthy_service_cannot_pass_before_timeout(self):
        old = self.state(1200, "old")
        accepted = subprocess.CompletedProcess([], 0, "")
        with (
            patch.object(engines, "_hy_service", side_effect=[old, accepted, old]),
            patch.object(engines, "_hy_health", return_value=True) as health,
            patch.object(engines.time, "monotonic", side_effect=[0, 1, 91]),
            patch.object(engines.time, "sleep"),
        ):
            with self.assertRaisesRegex(engines.TranslationError, "重启超时"):
                engines.restart_hy()
        health.assert_not_called()

    def test_restart_reports_missing_service_without_running_restart(self):
        missing = subprocess.CompletedProcess([], 1, "LoadState=not-found\n")
        with patch.object(engines, "_hy_service", return_value=missing) as systemctl:
            with self.assertRaisesRegex(engines.TranslationError, "安装 hy-mt2.service"):
                engines.restart_hy()
        systemctl.assert_called_once()
        self.assertEqual(systemctl.call_args.args[0], "show")

    def test_restart_reports_command_failure_or_failed_service(self):
        old = self.state(1200, "old")
        denied = subprocess.CompletedProcess([], 1, "")
        accepted = subprocess.CompletedProcess([], 0, "")
        failed = self.state(0, "new", active="failed")
        for results, message in (([old, denied], "无法重启"), ([old, accepted, failed], "重启失败")):
            with self.subTest(message=message), patch.object(engines, "_hy_service", side_effect=results):
                with self.assertRaisesRegex(engines.TranslationError, message) as error:
                    engines.restart_hy()
                self.assertFalse(error.exception.restart_recommended)

    def test_restart_can_be_cancelled_before_command_or_while_waiting(self):
        old = self.state(1200, "old")
        accepted = subprocess.CompletedProcess([], 0, "")
        with patch.object(engines, "_hy_service") as systemctl:
            with self.assertRaisesRegex(engines.TranslationError, "已取消重启"):
                engines.restart_hy(cancelled=lambda: True)
        systemctl.assert_not_called()

        cancelled = Event()
        with (
            patch.object(engines, "_hy_service", side_effect=[old, accepted, old]) as systemctl,
            patch.object(engines.time, "sleep", side_effect=lambda _: cancelled.set()),
        ):
            with self.assertRaisesRegex(engines.TranslationError, "已取消等待"):
                engines.restart_hy(cancelled=cancelled.is_set)
        self.assertEqual(systemctl.call_count, 3)


if __name__ == "__main__":
    unittest.main()
