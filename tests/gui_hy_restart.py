"""Exercise the manual Hy-MT2 restart with a fake service in real GTK/WebKit.

    dbus-run-session -- xvfb-run -a /usr/bin/python3 -B tests/gui_hy_restart.py --isolated-display

Set LINGUA_TEST_APP_DIR to an application directory from an extracted .deb and
LINGUA_TEST_SCREENSHOTS to a directory for the toolbar snapshots.
"""

import argparse
import importlib
import json
import os
import sys
import tempfile
import threading
import traceback
import uuid
from pathlib import Path

from gui_translation_recovery import SmokeTest, write_epub


TOOLBAR_RESTART = "#restart-hy"
RESTART_STATUS = "#hy-service-status"
FAILED_RESTART = "Mock service never became ready."
CURRENT = "原有译文"
PREVIOUS = "上一版译文"
CANDIDATE = "待比较译文"


class FakeRestarts:
    def __init__(self, error_type):
        self.error_type = error_type
        self.lock = threading.Lock()
        self.main_thread = threading.get_ident()
        self.plans = []
        self.calls = 0

    def plan(self, error=""):
        release = threading.Event()
        with self.lock:
            self.plans.append((release, error))
        return release

    def count(self):
        with self.lock:
            return self.calls

    def restart(self, cancelled=None):
        assert threading.get_ident() != self.main_thread, "Restart blocked the GTK thread"
        with self.lock:
            attempt = self.calls
            self.calls += 1
            assert attempt < len(self.plans), "Unexpected Hy-MT2 restart"
            release, error = self.plans[attempt]
        if not release.wait(12):
            raise self.error_type("Fake restart was never released")
        if cancelled and cancelled():
            raise self.error_type("Restart was cancelled")
        if error:
            raise self.error_type(error)

    def clear(self):
        for event, _ in self.plans:
            event.set()


class RestartSmoke(SmokeTest):
    def prepare(self):
        self.restarts = FakeRestarts(self.app.TranslationError)
        self.first_error = "The first issue needs a manual restart."
        self.saved_source = "The first issue has a cached translation."
        self.old_source = "Old issue text must not be queued after a restart."
        self.new_source = "New issue text must resume when the service is ready."
        filler = " ".join(["This sentence provides room to scroll through the issue."] * 10)
        self.add_article("First issue", self.saved_source, self.first_error,
                         *(f"Paragraph {index}. {filler}" for index in range(12)))
        self.waiting_article = self.add_article("Waiting in the old issue", self.old_source)
        self.other_issue = self.issue.with_name("other-issue.epub")
        self.other_title = "Second issue"
        write_epub(self.issue, self.articles)
        write_epub(self.other_issue, [(self.other_title, "", (self.new_source,))])

        store = self.app.ReaderStore()
        try:
            store.set_setting("auto", False)
            store.set_setting("engine", "hy")
            store.set_setting("appearance", {"readingLayout": "stacked"})
            self.saved_key = self.app.ReaderWindow.cache_key(self.saved_source, "hy")
            store.set_translation(self.saved_key, PREVIOUS)
            store.set_candidate(self.saved_key, CURRENT)
            assert store.choose_translation(self.saved_key, "candidate", CURRENT)
            store.set_candidate(self.saved_key, CANDIDATE)
            for title in (self.articles[0][0], self.articles[1][0], self.other_title):
                store.set_translation(self.app.ReaderWindow.cache_key(title, "hy"), "缓存标题")
        finally:
            store.db.close()

        self.recommend_restart = threading.Event()
        self.review_started = threading.Event()
        self.review_release = threading.Event()
        self.review_finished = threading.Event()
        translate_default = self.fake.translate("hy")

        def translate_hy(source, callback=None, **options):
            if source == self.saved_source:
                self.review_started.set()
                if not self.review_release.wait(12):
                    raise self.app.TranslationError("Fake retranslation was never released")
                self.review_finished.set()
                return "旧任务迟到的候选译文"
            if source == self.first_error and self.recommend_restart.is_set():
                self.recommend_restart.clear()
                with self.fake.lock:
                    self.fake.calls["hy", source] += 1
                raise self.app.TranslationError("模拟模型重复输出", restart_recommended=True)
            return translate_default(source, callback, **options)

        self.app.translate_hy = translate_hy
        self.app.translate = self.fake.translate("argos")
        self.app.restart_hy = self.restarts.restart
        engines = importlib.import_module("translate")
        engines.restart_hy = self.restarts.restart

        def unexpected_service_call(*_args):
            raise AssertionError("The GUI test must not call the real Hy-MT2 service")

        engines._hy_service = unexpected_service_call

    def wait_restart(self, state):
        self.wait(lambda: self.js(f"document.querySelector({json.dumps(RESTART_STATUS)})?.dataset.state") == state,
                  f"Hy-MT2 service status {state}")

    def wait_button(self, selector, *, disabled):
        self.wait(lambda: self.js(f"document.querySelector({json.dumps(selector)})?.disabled") is disabled,
                  f"{selector} disabled={disabled}")

    def check_header_widths(self, state):
        controls = f".brand, #open-book, #storage-settings, .engine-control, .auto-control, {TOOLBAR_RESTART}"
        screenshots = os.environ.get("LINGUA_TEST_SCREENSHOTS")
        for width in (680, 900, 1180):
            self.window.resize(width, 780)
            self.wait(lambda: self.js("innerWidth") == width, f"window width {width}")
            layout = self.js(f"""(() => {{
                const toolbar = document.querySelector('.toolbar');
                const chrome = document.querySelector('.app-chrome');
                const status = document.querySelector({json.dumps(RESTART_STATUS)});
                const controls = Array.from(toolbar.querySelectorAll({json.dumps(controls)}));
                if (!status.hidden) controls.push(status);
                const clipped = controls.filter(control => {{
                    const box = control.getBoundingClientRect();
                    const containing = (control === status ? chrome : toolbar).getBoundingClientRect();
                    return box.width < 1 || box.height < 1 || box.left < containing.left - 1 ||
                        box.right > Math.min(containing.right, innerWidth) + 1 || box.top < containing.top - 1 ||
                        box.bottom > containing.bottom + 1 || control.scrollWidth > control.clientWidth + 1;
                }}).map(control => control.id || control.className);
                return {{clipped, overflow: Math.max(document.documentElement.scrollWidth - innerWidth,
                         toolbar.scrollWidth - toolbar.clientWidth), height: Math.ceil(chrome.getBoundingClientRect().bottom)}};
            }})()""")
            assert not layout["clipped"] and layout["overflow"] <= 1, f"Clipped at {width}px ({state}): {layout}"
            if screenshots and width in (680, 1180):
                self.save_header(Path(screenshots) / f"hy-{state}-{width}.png", width, layout["height"])

    def save_header(self, path, width, height):
        from gi.repository import Gdk

        self.pump(0.12)
        pixbuf = Gdk.pixbuf_get_from_window(self.window.get_window(), 0, 0, width, height)
        assert pixbuf is not None, f"No GTK screenshot for {path.name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        pixbuf.savev(str(path), "png", [], [])

    def wait_column_fit(self):
        geometry = """(() => {
            const pane = document.querySelector('#reading-pane');
            const scale = parseFloat(getComputedStyle(pane).getPropertyValue('--article-scale')) || 1;
            return [pane.hasAttribute('data-paged'),
                    parseFloat(pane.style.getPropertyValue('--column-height')) * scale,
                    pane.clientHeight - 24, pane.offsetHeight - pane.clientHeight];
        })()"""

        def fitted():
            paged, column, available, scrollbar = self.js(geometry)
            # Allow the small native layout adjustment after first pagination.
            # A missing reflow for the status row is taller than this allowance.
            return paged and column is not None and abs(column - available) <= max(10, scrollbar)

        try:
            self.wait(fitted, "column height follows header status")
        except AssertionError as error:
            raise AssertionError(f"{error}: {self.js(geometry)}") from error

    def assert_saved_versions(self):
        store = self.window.store
        assert store.translation(self.saved_key) == CURRENT
        assert store.translation_versions(self.saved_key) == {"previous": PREVIOUS, "candidate": CANDIDATE}

    def simulate_anomaly(self):
        self.recommend_restart.set()
        self.click('[data-block="1"] :is([data-translate], [data-retry]):not([hidden])')
        self.wait_states("error", 1)
        request_button = '[data-block="1"] button[data-restart-hy]:not([hidden])'
        self.wait_button(request_button, disabled=False)
        return request_button

    def change_engine(self, value):
        self.select("#translation-engine", value)
        self.wait(lambda: self.window.engine == value, f"active engine {value}")

    def verify_manual_controls(self):
        self.choose_article(0)
        self.change_engine("argos")
        self.change_engine("hy")
        self.wait_states("done", 0)
        self.simulate_anomaly()
        assert self.restarts.count() == 0, "Opening, selecting an engine, or a model anomaly triggered a restart"
        assert self.fake.count(self.first_error) == 1

        self.select("#reading-layout", "columns")
        self.wait_column_fit()
        self.click('[data-retranslate="0"]')
        self.wait(self.review_started.is_set, "start a retranslation before restarting")
        release = self.restarts.plan()
        self.js(f"document.querySelector('{TOOLBAR_RESTART}').click(); "
                f"document.querySelector('{TOOLBAR_RESTART}').click(); true")
        self.wait_restart("restarting")
        self.wait_button(TOOLBAR_RESTART, disabled=True)
        self.wait_column_fit()
        self.check_header_widths("restarting")
        assert self.restarts.count() == 1, "Repeated clicks started another service operation"
        release.set()
        self.wait_restart("ready")
        self.wait_button(TOOLBAR_RESTART, disabled=False)
        self.wait_column_fit()
        self.check_header_widths("ready")
        self.review_release.set()
        self.wait(self.review_finished.is_set, "deliver the old retranslation result")
        self.pump(0.15)
        assert self.fake.count(self.first_error) == 1, "Restart enabled auto translation"
        assert self.translated_text(0) == CURRENT
        assert self.js('!document.querySelector(\'[data-compare-translation="0"]\').hidden')
        self.assert_saved_versions()
        print("PASS manual toolbar restart, duplicate protection, late review ignored and 680/900/1180px header", flush=True)

        button = self.simulate_anomaly()
        release = self.restarts.plan(FAILED_RESTART)
        self.click(button)
        self.wait_restart("restarting")
        release.set()
        self.wait_restart("error")
        self.wait_column_fit()
        self.check_header_widths("error")
        status = self.js(f"document.querySelector({json.dumps(RESTART_STATUS)}).textContent")
        assert FAILED_RESTART in status, status
        self.wait_button(TOOLBAR_RESTART, disabled=False)
        assert self.restarts.count() == 2, "A failed manual restart scheduled another restart"

        release = self.restarts.plan()
        self.click(TOOLBAR_RESTART)
        self.wait_restart("restarting")
        self.change_auto(True)
        assert self.fake.count(self.first_error) == 2, "Hy translation did not pause until readiness"
        release.set()
        self.wait_restart("ready")
        self.wait_states("done", 1)
        assert self.fake.count(self.first_error) == 3
        self.select("#reading-layout", "stacked")
        self.assert_saved_versions()
        print("PASS anomaly-card restart, visible failure, explicit retry, and auto translation resumes after readiness", flush=True)

    def verify_switching(self):
        self.change_auto(False)
        self.js("document.querySelector('#reading-pane').scrollTop=200; true")
        setting = f"progress:{self.issue}"
        progress = self.wait(lambda: (saved := self.window.store.setting(setting)) and saved[1] >= 150 and saved,
                             "saved reading offset")
        self.window.receive_path(self.other_issue)
        self.wait(lambda: self.window.path == self.other_issue, "second issue tab opens")
        self.wait(lambda: self.js("!document.querySelector('#issue-cover').hidden"), "other issue cover")
        self.click("#read-article")
        self.wait(lambda: self.js("document.querySelector('.article-title')?.textContent") == self.other_title,
                  "read the other issue")
        self.js("document.querySelectorAll('.issue-tab-title')[0].click(); true")
        self.wait(lambda: self.window.path == self.issue, "return to the first issue")
        self.wait(lambda: self.js("document.querySelector('#reading-pane').scrollTop") >= 150, "old issue restores reading offset")
        assert self.window.store.setting(setting)[0] == progress[0]
        self.choose_article(self.waiting_article)

        release = self.restarts.plan()
        self.click(TOOLBAR_RESTART)
        self.wait_restart("restarting")
        self.change_auto(True)
        self.js("document.querySelectorAll('.issue-tab-title')[1].click(); true")
        self.wait(lambda: self.window.path == self.other_issue, "switch issue during restart")
        self.wait(lambda: self.js("document.querySelector('.article-title')?.textContent") == self.other_title,
                  "second article remains displayed")
        self.change_engine("argos")
        self.wait_states("done", 0)
        assert self.translated_text(0) == self.fake.render("argos", self.new_source)
        assert self.fake.count(self.new_source) == 0
        self.change_engine("hy")
        self.wait_restart("restarting")
        assert self.fake.count(self.old_source) == self.fake.count(self.new_source) == 0
        release.set()
        self.wait_restart("ready")
        self.wait_states("done", 0)
        assert self.translated_text(0) == self.fake.render("hy", self.new_source)
        assert self.fake.count(self.old_source) == 0
        assert self.fake.count(self.new_source) == 1
        assert self.window.store.setting(setting)[0] == self.waiting_article
        assert self.restarts.count() == 4
        self.assert_saved_versions()
        print("PASS switching issue/engine while busy preserves progress; only current Hy viewport resumes", flush=True)

    def run_cases(self):
        try:
            self.window = self.wait(lambda: self.reader.window, "GTK window")
            self.wait(lambda: self.js("document.querySelector('#cover-image')?.naturalWidth"), "EPUB cover")
            self.verify_manual_controls()
            self.verify_switching()
        except Exception:
            self.failed = True
            traceback.print_exc()
        finally:
            if self.reader.window is not None:
                self.reader.window.destroy()
            self.restarts.clear()
            self.review_release.set()
            self.reader.quit()
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--isolated-display", action="store_true", help="confirm use of a separate X display")
    args = parser.parse_args()
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not args.isolated_display or not os.environ.get("DISPLAY") or not bus or str(runtime / "bus") in bus:
        parser.error("Use an isolated session: dbus-run-session -- xvfb-run -a /usr/bin/python3 -B "
                     "tests/gui_hy_restart.py --isolated-display")

    app_dir = Path(os.environ.get("LINGUA_TEST_APP_DIR", Path(__file__).resolve().parents[1] / "issue_reader")).resolve()
    if not all((app_dir / name).is_file() for name in ("app.py", "reader.html", "translate.py")):
        parser.error(f"Expected app.py, reader.html, and translate.py in {app_dir}")
    with tempfile.TemporaryDirectory(prefix="lingua-hy-restart-") as directory:
        profile = Path(directory)
        for setting in ("STATE", "CONFIG", "CACHE", "DATA"):
            os.environ[f"XDG_{setting}_HOME"] = str(profile / setting.lower())
        os.environ.update(GTK_USE_PORTAL="0", GIO_USE_VFS="local", GSETTINGS_BACKEND="memory", NO_AT_BRIDGE="1")
        sys.path.insert(0, str(app_dir))
        app = importlib.import_module("app")
        from gi.repository import GLib, Gtk

        assert Path(app.__file__).resolve().parent == app_dir and app.APP_DIR == app_dir
        if not Gtk.init_check()[0]:
            parser.error("GTK cannot open the isolated X display")
        if not hasattr(app, "restart_hy"):
            parser.error(f"This application does not provide manual Hy-MT2 restart: {app_dir}")
        app.APP_ID = f"local.issue.Reader.RestartQA{uuid.uuid4().hex}"
        print(f"Testing Lingua from {app_dir}", flush=True)
        return RestartSmoke(app, GLib, profile).run()


if __name__ == "__main__":
    raise SystemExit(main())
