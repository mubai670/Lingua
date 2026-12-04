import sys
import unittest
from collections import deque
from inspect import getattr_static
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch


READER_DIRECTORY = Path(__file__).resolve().parents[1] / "issue_reader"
with patch.object(sys, "path", [str(READER_DIRECTORY), *sys.path]):
    from issue_reader import app


class FakeClock:
    def __init__(self):
        self.now = 0
        self.next_id = 0
        self.timers = {}

    def timeout_add(self, delay, callback, *args):
        self.next_id += 1
        self.timers[self.next_id] = (self.now + delay, callback, args)
        return self.next_id

    def source_remove(self, source):
        return self.timers.pop(source, None) is not None

    def advance(self, milliseconds):
        self.now += milliseconds
        for source, (due, callback, args) in list(self.timers.items()):
            if due <= self.now:
                del self.timers[source]
                callback(*args)


class ReaderFixture:
    def __init__(self):
        self.path = Path("/fixture.epub")
        self.engine = "hy"
        self.auto = True
        self.closed = self.showing_cover = False
        self.generation = 1
        self.article_index = 0
        self.articles = [
            ("Asia", {
                "title": f"Article {i}", "subtitle": "Description",
                "blocks": [
                    {"kind": "paragraph", "text": f"First paragraph in article {i}."},
                    {"kind": "paragraph", "text": f"Next paragraph in article {i}."},
                ],
            })
            for i in range(2)
        ]
        self.sections = []
        self.visible = []
        self.active = {}
        self.hy_restart_cancel = None
        self.manual = deque()
        self.section_queue = deque()
        self.title_batch = None
        self.failed = {}
        self.auto_retry_epoch = 0
        self.auto_retry_attempts = {}
        self.auto_retry_timers = {}
        self.translations = {}
        self.store = Mock()
        self.store.translation.side_effect = lambda key: self.translations.get(key, "")
        self.store.set_translation.side_effect = self.translations.setdefault
        self.store.translation_versions.return_value = {"previous": "上一版", "candidate": "候选译文"}
        self.send = Mock()

    def __getattr__(self, name):
        return getattr_static(app.ReaderWindow, name).__get__(self, type(self))


class AutomaticTranslationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.reader = ReaderFixture()
        self.clock = FakeClock()
        clock_patch = patch.object(app, "GLib", self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        # Leave workers pending until the test explicitly supplies the engine result.
        worker_patch = patch.object(app, "threading", Mock(Event=Event))
        worker_patch.start()
        self.addCleanup(worker_patch.stop)

    def see(self, *blocks):
        self.reader.visible = list(blocks)
        self.reader.next_translation()

    def finish(self, *, text="", retryable=True):
        reader = self.reader
        job, cancel = reader.active[reader.engine]
        source = reader.source(job.block, article_index=job.article)
        key = job.review_key or reader.cache_key(source, reader.engine)
        reader.translation_finished(job, key, cancel, text, "fixture failure", retryable)
        return job

    def status(self, block, message="translation"):
        return [
            call.kwargs for call in self.reader.send.call_args_list
            if call.args == (message,) and (message != "translation" or call.kwargs["block"] == block)
        ][-1]

    def test_waits_five_and_fifteen_seconds_then_exhausts_without_blocking_fresh_work(self):
        self.see(0, 1)
        self.finish()
        self.assertEqual(self.status(0)["retryIn"], 5)
        self.assertEqual(self.reader.active["hy"][0].block, 1)
        self.finish(text="第二段译文")
        self.clock.advance(4999)
        self.assertEqual(self.status(0)["status"], "error")
        self.clock.advance(1)
        self.assertEqual(self.status(0)["status"], "idle")
        self.assertNotIn(0, self.reader.visible)
        self.assertFalse(self.reader.active)
        self.see(1)
        self.assertFalse(self.reader.active)

        self.see(0, 1)
        self.finish()
        self.assertEqual(self.status(0)["retryIn"], 15)
        self.clock.advance(14999)
        self.assertEqual(self.status(0)["status"], "error")
        self.clock.advance(1)
        self.assertEqual(self.status(0)["status"], "idle")
        self.assertFalse(self.reader.active)

        self.see(0, 1)
        self.finish()
        self.assertTrue(self.status(0)["retryExhausted"])
        self.assertFalse(self.clock.timers)
        self.see(0)
        self.assertFalse(self.reader.active)
        self.clock.advance(60000)
        self.assertEqual(self.status(0)["status"], "error")
        self.reader.set_auto_translation(False)
        self.reader.set_auto_translation(True)
        self.see(0)
        self.finish()
        self.assertEqual(self.status(0)["retryIn"], 5)

    def test_auto_off_then_on_clears_ordinary_error_states_and_preserves_cache(self):
        reader = self.reader
        reader.failed.update({
            (0, -2): app.TranslationFailure("title failure"),
            (0, -1): app.TranslationFailure("subtitle failure"),
        })
        key = reader.cache_key(reader.source(1), reader.engine)
        reader.translations[key] = "既有译文"
        self.see(0)
        self.finish()
        reader.set_auto_translation(False)
        self.assertIn((0, 0), reader.failed)
        self.assertFalse(self.clock.timers)
        self.assertNotIn("retryIn", self.status(0))
        reader.set_auto_translation(True)
        self.assertFalse(reader.failed)
        self.assertFalse(reader.visible)
        for block in (-2, -1, 0):
            self.assertEqual(self.status(block)["status"], "idle")
        self.assertEqual(self.status(-2, "title-translation")["status"], "idle")
        self.assertEqual(reader.translations, {key: "既有译文"})
        reader.store.set_candidate.assert_not_called()
        self.see(0)
        self.assertEqual(self.finish().block, 0)
        self.assertEqual(self.status(0)["retryIn"], 5)

    def test_late_worker_error_after_rapid_toggle_cannot_poison_new_cycle(self):
        reader = self.reader
        self.see(0)
        old_job, cancel = reader.active["hy"]
        reader.set_auto_translation(False)
        self.assertTrue(cancel.is_set())
        self.assertEqual(self.status(0)["status"], "idle")
        reader.set_auto_translation(True)
        self.see(0)
        self.assertIs(reader.active["hy"][0], old_job)
        self.finish()
        new_job, _ = reader.active["hy"]
        self.assertNotEqual(old_job.auto_epoch, new_job.auto_epoch)
        self.assertNotIn((0, 0), reader.failed)
        self.assertFalse(self.clock.timers)

    def test_navigation_and_invalidation_remove_scheduled_callbacks(self):
        reader = self.reader
        self.see(0)
        old_job = self.finish()
        source, token = reader.auto_retry_timers[old_job]
        reader.select_article(1, 0)
        self.assertNotIn(source, self.clock.timers)
        self.assertFalse(reader.release_auto_retry(old_job, token))
        self.assertEqual(reader.article_index, 1)
        self.assertIn((0, 0), reader.failed)
        self.assertFalse(reader.active)

        self.see(0)
        newer_job = self.finish()
        newer_source, newer_token = reader.auto_retry_timers[newer_job]
        reader.invalidate_translations()
        self.assertNotIn(newer_source, self.clock.timers)
        self.assertFalse(reader.release_auto_retry(newer_job, newer_token))
        self.assertFalse(reader.failed)

    def test_late_worker_error_does_not_affect_a_different_article(self):
        reader = self.reader
        self.see(0)
        reader.select_article(1, 0)
        self.see(0)
        previous = self.finish()
        self.assertEqual(previous.article, 0)
        self.assertEqual(reader.active["hy"][0].article, 1)
        self.assertNotIn((0, 0), reader.failed)
        self.assertFalse(self.clock.timers)

    def test_old_timer_cannot_release_the_same_block_from_a_new_cycle(self):
        reader = self.reader
        self.see(0)
        old_job = self.finish()
        _, old_token = reader.auto_retry_timers[old_job]
        reader.set_auto_translation(False)
        reader.set_auto_translation(True)
        self.see(0)
        latest_job = self.finish()
        latest = reader.auto_retry_timers[latest_job]
        self.assertFalse(reader.release_auto_retry(old_job, old_token))
        self.assertEqual(reader.auto_retry_timers[latest_job], latest)
        self.assertIn((0, 0), reader.failed)

    def test_permanent_and_manual_errors_do_not_schedule_automatic_retries(self):
        reader = self.reader
        self.see(0)
        self.finish(retryable=False)
        self.assertFalse(self.clock.timers)
        self.assertNotIn("retryIn", self.status(0))
        reader.request_translation(0)
        self.assertIsNone(reader.active["hy"][0].auto_epoch)
        self.finish()
        self.assertFalse(self.clock.timers)
        self.assertEqual(self.status(0)["status"], "error")

    def test_worker_preserves_the_engine_error_retry_classification(self):
        reader = self.reader
        self.see(0)
        job, cancel = reader.active["hy"]
        source = reader.source(0)
        key = reader.cache_key(source, reader.engine)
        with (
            patch.object(self.clock, "idle_add", create=True, side_effect=lambda callback, *args: callback(*args)),
            patch.object(app, "translate_hy", side_effect=app.TranslationError("timeout", retryable=True)),
        ):
            reader.run_translation(job, key, source, cancel)
        self.assertEqual(self.status(0)["text"], "timeout")
        self.assertEqual(self.status(0)["retryIn"], 5)

    def test_manual_retry_replaces_pending_backoff_and_bulk_errors_do_not_loop(self):
        reader = self.reader
        self.see(0)
        self.finish()
        self.assertTrue(self.clock.timers)
        reader.request_translation(0)
        self.assertFalse(self.clock.timers)
        self.finish(text="手动生成的译文")

        self.see()
        reader.start_title_batch([])
        self.clock.advance(150)
        self.assertIsNone(reader.active["hy"][0].auto_epoch)
        self.finish()
        self.finish()
        self.assertIsNone(reader.title_batch)
        self.assertFalse(self.clock.timers)

    def test_disabling_auto_does_not_repeat_a_title_shared_with_the_bulk_batch(self):
        reader = self.reader
        self.see(-2)
        shared, cancel = reader.active["hy"]
        reader.start_title_batch([])
        self.assertIn(shared, reader.title_batch.pending)
        reader.set_auto_translation(False)
        self.assertFalse(cancel.is_set())
        self.finish()
        self.assertEqual(reader.title_batch.failed, 1)
        self.assertEqual(reader.active["hy"][0].article, 1)
        self.assertFalse(reader.auto_retry_timers)

    def test_cancelling_batch_before_adopted_title_starts_clears_old_countdown(self):
        reader = self.reader
        self.see(-2)
        self.finish()
        self.assertEqual(self.status(-2)["retryIn"], 5)
        reader.start_title_batch([])
        reader.cancel_title_batch()
        self.clock.advance(60000)
        self.assertEqual(self.status(-2)["status"], "idle")
        self.assertEqual(self.status(-2, "title-translation")["status"], "idle")
        self.assertNotIn((0, -2), reader.failed)
        self.assertFalse(reader.active)
        self.assertFalse(reader.auto_retry_timers)
        self.see(-2)
        self.assertEqual(reader.active["hy"][0].block, -2)

    def test_shared_cached_translation_and_versions_replace_an_old_article_error(self):
        reader = self.reader
        original = reader.articles[0][1]["blocks"][0]["text"]
        reader.articles[1][1]["blocks"][0]["text"] = original
        self.see(0)
        self.finish(retryable=False)
        self.assertIn((0, 0), reader.failed)

        reader.select_article(1, 0)
        self.see(0)
        self.finish(text="跨文章复用译文")
        reader.send.reset_mock()
        reader.select_article(0, 0)
        rendered = next(call.kwargs for call in reader.send.call_args_list if call.args == ("article",))
        self.assertEqual(rendered["blocks"][0]["translation"], "跨文章复用译文")
        self.assertEqual(rendered["blocks"][0]["review"], {"candidate": "候选译文", "previous": "上一版"})
        self.assertNotIn((0, 0), reader.failed)
        self.assertFalse(any(call.args == ("translation",) for call in reader.send.call_args_list))
        self.see(0)
        self.assertFalse(reader.active)

    def test_manual_request_joining_in_flight_automatic_work_survives_auto_off(self):
        reader = self.reader
        self.see(0)
        original_job, cancel = reader.active["hy"]
        reader.request_translation(0)
        promoted_job, promoted_cancel = reader.active["hy"]
        self.assertIsNone(promoted_job.auto_epoch)
        self.assertIs(promoted_cancel, cancel)
        self.assertFalse(reader.manual)

        reader.set_auto_translation(False)
        self.assertFalse(cancel.is_set())
        key = reader.cache_key(reader.source(0), reader.engine)
        reader.translation_finished(original_job, key, cancel, "", "fixture error", retryable=True)
        self.assertEqual(self.status(0)["status"], "error")
        self.assertFalse(reader.active)
        self.assertFalse(self.clock.timers)


if __name__ == "__main__":
    unittest.main()
