import json
import unittest
from threading import Event
from unittest.mock import Mock, patch

from test_translation_recovery import FakeClock, ReaderFixture, app


class HyServiceControlsTests(unittest.TestCase):
    def setUp(self):
        self.reader = ReaderFixture()
        self.reader.document_revision = 1
        self.clock = FakeClock()
        self.clock.idle_add = lambda callback, *args: callback(*args)
        self.threads = Mock(Event=Event)
        for target, name, value in (
            (app, "GLib", self.clock),
            (app, "threading", self.threads),
        ):
            override = patch.object(target, name, value)
            override.start()
            self.addCleanup(override.stop)

    def messages(self, kind):
        return [call.kwargs for call in self.reader.send.call_args_list if call.args == (kind,)]

    def action(self, name, **fields):
        result = Mock()
        result.get_js_value().to_string.return_value = json.dumps({
            "action": name, "issue": str(self.reader.path), "revision": self.reader.document_revision, **fields,
        })
        self.reader.on_message(None, result)

    def test_manual_restart_is_global_and_duplicate_requests_share_one_worker(self):
        self.action("restart-hy", issue="/previous-book.epub", revision=0)
        cancel = self.reader.hy_restart_cancel
        self.assertIsNotNone(cancel)
        self.action("restart-hy")
        self.assertIs(self.reader.hy_restart_cancel, cancel)
        self.threads.Thread.assert_called_once()
        self.assertEqual(self.threads.Thread.call_args.kwargs["args"], (cancel,))
        self.assertEqual([message["state"] for message in self.messages("hy-service")], ["restarting"])

    def test_restart_interrupts_hy_jobs_without_touching_selected_versions_or_argos(self):
        reader = self.reader
        source = reader.source(0)
        key = reader.cache_key(source, "hy")
        old_job, old_cancel = reader.job(0, automatic=True), Event()
        argos = app.TranslationJob(reader.generation, 0, 0, "argos"), Event()
        reader.active.update(hy=(old_job, old_cancel), argos=argos)

        review_source = reader.source(1)
        review_key = reader.cache_key(review_source, "hy")
        reader.translations[review_key] = "当前译文"
        reader.manual.extend([reader.job(-1), reader.job(1, review_key=review_key)])
        reader.sections = [{"title": "World"}]
        reader.section_queue.append(0)
        title = reader.job(-2)
        reader.title_batch = app.TitleBatch(1, {title: reader.source(-2)})
        reader.visible = [0, 1]

        reader.request_hy_restart()
        self.assertTrue(old_cancel.is_set())
        self.assertEqual(reader.active, {"argos": argos})
        self.assertFalse(reader.manual)
        self.assertFalse(reader.section_queue)
        self.assertFalse(reader.visible)
        self.assertIsNone(reader.title_batch)
        self.assertEqual({message["block"] for message in self.messages("translation")}, {-1, 0})
        self.assertEqual(self.messages("section-translation")[-1]["status"], "error")
        self.assertEqual(self.messages("titles-progress")[-1]["status"], "idle")
        self.assertIn("保留", self.messages("titles-progress")[-1]["message"])
        review = self.messages("translation-review")[-1]
        self.assertEqual(review["status"], "error")
        self.assertEqual(review["current"], "当前译文")
        self.assertEqual(review["candidate"], "候选译文")
        self.assertEqual(review["previous"], "上一版")

        reader.send.reset_mock()
        reader.translation_partial(old_job, old_cancel, "迟到的流式文本")
        reader.translation_finished(old_job, key, old_cancel, "迟到的旧译文", "")
        reader.send.assert_not_called()
        self.assertNotIn(key, reader.translations)
        self.assertEqual(reader.translations[review_key], "当前译文")
        reader.store.set_candidate.assert_not_called()

    def test_success_resumes_only_a_fresh_visible_report(self):
        reader = self.reader
        reader.failed[(0, 0)] = app.TranslationFailure("模型错误", True)
        reader.request_hy_restart()
        self.action("visible", article=0, engine="hy", blocks=[0])
        self.action("translate", article=0, engine="hy", block=1)
        self.assertFalse(reader.active)
        self.assertFalse(reader.manual)
        reader.finish_hy_restart(reader.hy_restart_cancel)
        self.assertFalse(reader.visible)
        self.assertFalse(reader.failed)
        self.assertFalse(reader.active)
        self.assertEqual(self.messages("translation")[-1]["status"], "idle")
        self.assertEqual(self.messages("hy-service")[-1]["state"], "ready")
        self.action("visible", article=0, engine="hy", blocks=[0])
        self.assertEqual(reader.active["hy"][0].block, 0)

    def test_success_preserves_auto_off_and_argos_remains_usable_during_restart(self):
        reader = self.reader
        reader.auto = False
        reader.request_hy_restart()
        cancel = reader.hy_restart_cancel
        reader.select_engine("argos", 0, None)
        self.action("translate", article=0, engine="argos", block=0)
        active = reader.active["argos"]
        reader.finish_hy_restart(cancel)
        self.assertFalse(reader.auto)
        self.assertIs(reader.active["argos"], active)
        self.assertFalse(active[1].is_set())
        self.assertEqual(self.messages("hy-service")[-1]["state"], "ready")
        reader.request_hy_restart()
        self.assertIsNone(reader.hy_restart_cancel)

    def test_success_during_a_tab_change_leaves_old_cache_and_work_detached(self):
        reader = self.reader
        reader.request_hy_restart()
        cancel = reader.hy_restart_cancel
        old_generation = reader.generation
        reader.invalidate_translations()
        reader.document_revision = 2
        reader.select_article(1, 0)
        self.action("visible", article=1, engine="hy", blocks=[1])
        self.assertFalse(reader.active)
        reader.finish_hy_restart(cancel)
        self.assertFalse(reader.active)
        self.action("visible", article=1, engine="hy", blocks=[1])
        job, _ = reader.active["hy"]
        self.assertEqual((job.generation, job.article, job.block), (old_generation + 1, 1, 1))

    def test_failure_surfaces_service_error_and_user_can_retry(self):
        reader = self.reader
        reader.failed[(0, 0)] = app.TranslationFailure("原有错误", True)
        reader.request_hy_restart()
        cancel = reader.hy_restart_cancel
        reader.visible = [0]
        with patch.object(app, "restart_hy", side_effect=app.TranslationError("服务加载失败")) as helper:
            reader.run_hy_restart(cancel)
        helper.assert_called_once_with(cancelled=cancel.is_set)
        self.assertEqual(self.messages("hy-service")[-1], {"state": "error", "text": "服务加载失败"})
        self.assertIn((0, 0), reader.failed)
        self.assertFalse(reader.active)
        self.assertFalse(reader.visible)
        reader.request_hy_restart()
        self.assertIsNot(reader.hy_restart_cancel, cancel)
        reader.finish_hy_restart(cancel)
        self.assertEqual(self.messages("hy-service")[-1]["state"], "restarting")

    def test_closing_cancels_monitoring_and_ignores_late_results(self):
        reader = self.reader
        reader.request_hy_restart()
        cancel = reader.hy_restart_cancel
        reader.cancel_hy_restart()
        self.assertTrue(cancel.is_set())
        reader.finish_hy_restart(cancel)
        self.assertEqual([message["state"] for message in self.messages("hy-service")], ["restarting"])

    def test_anomaly_recommends_restart_without_running_it_for_translation_or_review(self):
        reader = self.reader
        reader.visible = [0]
        reader.next_translation()
        job, cancel = reader.active["hy"]
        key = reader.cache_key(reader.source(0), "hy")
        reader.translation_finished(job, key, cancel, "", "检测到重复输出", restart_recommended=True)
        self.assertTrue(self.messages("translation")[-1]["restartRecommended"])
        reader.select_article(0, 0)
        self.assertTrue(self.messages("translation")[-1]["restartRecommended"])

        reader.translations[key] = "保留当前译文"
        reader.request_retranslation(0)
        job, cancel = reader.active["hy"]
        reader.translation_finished(job, key, cancel, "", "重译检测到重复输出", restart_recommended=True)
        review = self.messages("translation-review")[-1]
        self.assertTrue(review["restartRecommended"])
        self.assertEqual(review["current"], "保留当前译文")
        self.assertFalse(self.messages("hy-service"))
        self.assertIsNone(reader.hy_restart_cancel)
        self.assertEqual(self.threads.Thread.call_count, 2)


if __name__ == "__main__":
    unittest.main()
