"""Exercise translation recovery through GTK, WebKit, and the real worker queue.

Run on a separate X display and session bus, for example:
    dbus-run-session -- xvfb-run -a /usr/bin/python3 -B tests/gui_translation_recovery.py --isolated-display

Set LINGUA_TEST_APP_DIR to test the application directory from an extracted .deb.
"""

import argparse
import base64
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZipFile


RECOVERY_BLOCKS = (-2, -1, 0)
TRANSIENT = "Temporary model connection failure"
FATAL = "Repetitive model output"
POLL_INTERVAL = 0.012
COVER_IMAGE = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


def write_epub(path, articles):
    with ZipFile(path, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
        book.writestr("META-INF/container.xml", """
            <container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
              <rootfiles><rootfile full-path="book.opf"/></rootfiles>
            </container>""")
        manifest = []
        spine = []
        for index, (title, subtitle, paragraphs) in enumerate(articles):
            filename = f"article-{index}.xhtml"
            manifest.append(f'<item id="a{index}" href="{filename}" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="a{index}"/>')
            standfirst = f'<p class="standfirst">{escape(subtitle)}</p>' if subtitle else ""
            body = "".join(f"<p>{escape(text)}</p>" for text in paragraphs)
            book.writestr(filename, f"""
                <html xmlns="http://www.w3.org/1999/xhtml"><body>
                  <h1>{escape(title)}</h1>{standfirst}{body}
                </body></html>""")
        book.writestr("book.opf", f"""
            <package xmlns="http://www.idpf.org/2007/opf" version="3.0">
              <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                <dc:title>Translation recovery test</dc:title>
              </metadata>
              <manifest>
                <item id="cover-image" href="cover.gif" media-type="image/gif" properties="cover-image"/>
                {''.join(manifest)}
              </manifest>
              <spine>{''.join(spine)}</spine>
            </package>""")
        book.writestr("cover.gif", COVER_IMAGE)


class FakeTranslations:
    def __init__(self, error_class):
        self.error_class = error_class
        self.lock = threading.Lock()
        self.calls = Counter()
        self.failures = {}

    def fail(self, source, *, retryable, times=1):
        with self.lock:
            self.failures[source] = deque([retryable] * times)

    def count(self, source, engine="hy"):
        with self.lock:
            return self.calls[engine, source]

    def render(self, engine, source):
        return f"模拟译文（{engine}）：{source[:40]}"

    def translate(self, engine):
        def worker(source, _callback=None, **_options):
            with self.lock:
                self.calls[engine, source] += 1
                errors = self.failures.get(source) if engine == "hy" else None
                retryable = errors.popleft() if errors else None
            if retryable is not None:
                raise self.error_class(TRANSIENT if retryable else FATAL, retryable=retryable)
            return self.render(engine, source)

        return worker


class SmokeTest:
    def __init__(self, app, glib, profile):
        self.app = app
        self.glib = glib
        self.fake = FakeTranslations(app.TranslationError)
        self.failed = False
        self.window = None
        self.reader = app.ReaderApplication()
        self.articles = []
        self.issue = profile / "generated.epub"

    def add_article(self, title, *paragraphs, subtitle=""):
        self.articles.append((title, subtitle, paragraphs))
        return len(self.articles) - 1

    def prepare(self):
        self.recovery = {}
        self.progression = {}
        for layout in ("stacked", "columns"):
            headline = f"Recovery headline in {layout} layout"
            subtitle = f"Recovery standfirst in {layout} layout"
            body = f"Recovery paragraph in {layout} layout"
            saved = f"Already translated paragraph in {layout} layout"
            self.recovery[layout] = self.add_article(headline, body, saved, subtitle=subtitle)
            filler = " ".join(["Sentence length controls how much fits on the screen."] * 9)
            paragraphs = [f"Visible progression {layout} {index}. {filler}" for index in range(25)]
            self.progression[layout] = self.add_article(f"Progression in {layout} layout", *paragraphs)

        self.transient = self.add_article("Transient errors", "Recover after two transient errors")
        self.exhausted = self.add_article("Retry limit", "Persistent connection failure", "Fatal degeneration")
        self.cancellation = {
            mode: self.add_article(f"Cancel retry by {mode}", f"Canceled transient retry by {mode}")
            for mode in ("off", "article", "engine", "cover")
        }
        self.neutral = self.add_article("Different article", "Other article text stays independent")
        write_epub(self.issue, self.articles)

        store = self.app.ReaderStore()
        try:
            store.set_setting("auto", False)
            store.set_setting("engine", "hy")
            store.set_setting("appearance", {"readingLayout": "stacked"})
            for index, (title, subtitle, paragraphs) in enumerate(self.articles):
                if index in self.recovery.values():
                    saved_key = self.app.ReaderWindow.cache_key(paragraphs[1], "hy")
                    store.set_translation(saved_key, "原有译文")
                    store.set_candidate(saved_key, "候选译文")
                    for source in (title, subtitle, paragraphs[0]):
                        self.fake.fail(source, retryable=False)
                else:
                    store.set_translation(self.app.ReaderWindow.cache_key(title, "hy"), "已缓存标题")
        finally:
            store.db.close()
        self.app.translate_hy = self.fake.translate("hy")
        self.app.translate = self.fake.translate("argos")
        self.retry_delays = (0.6, 0.85)
        self.app.AUTO_RETRY_DELAYS = self.retry_delays

    def flush_events(self):
        context = self.glib.MainContext.default()
        while context.pending():
            context.iteration(False)

    def wait(self, condition, label, timeout=7):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.flush_events()
            value = condition()
            if value:
                return value
            time.sleep(POLL_INTERVAL)
        raise AssertionError(f"Timed out waiting for {label}")

    def pump(self, duration):
        until = time.monotonic() + duration
        while time.monotonic() < until:
            self.flush_events()
            time.sleep(POLL_INTERVAL)

    def js(self, code):
        response = []

        def finished(view, result, _data):
            try:
                value = view.evaluate_javascript_finish(result).to_json(0)
                response.append((json.loads(value) if value else None, None))
            except Exception as error:
                response.append((None, error))

        self.window.view.evaluate_javascript(code, -1, None, None, None, finished, None)
        self.wait(lambda: response, f"WebKit script {code[:80]}", timeout=4)
        value, error = response[0]
        if error:
            raise error
        return value

    def click(self, selector):
        self.js(f"document.querySelector({json.dumps(selector)}).click(); true")

    def select(self, selector, value):
        self.js(f"""
            (() => {{ const select = document.querySelector({json.dumps(selector)});
              select.value = {json.dumps(value)};
              select.dispatchEvent(new Event('change'));
              return true; }})()
        """)

    def states(self, *blocks):
        return self.js(f"""
            {json.dumps(blocks)}.map(index =>
              document.querySelector(`[data-block="${{index}}"] .translation-panel`)?.dataset.state)
        """)

    def wait_states(self, state, *blocks):
        self.wait(lambda: self.states(*blocks) == [state] * len(blocks), f"{state} for blocks {blocks}")

    def translated_text(self, block):
        selector = f'[data-block="{block}"] .translation-text'
        return self.js(f"document.querySelector({json.dumps(selector)})?.textContent")

    def choose_article(self, index):
        self.js(f"document.querySelectorAll('.toc-item')[{index}].click(); true")
        title = self.articles[index][0]
        self.wait(lambda: self.js("document.querySelector('.article-title')?.textContent") == title, title)

    def change_auto(self, enabled):
        if self.js("document.querySelector('#auto-translate').checked") != enabled:
            self.click("#auto-translate")
        self.wait(lambda: self.window.auto is enabled, f"auto enabled={enabled}")

    def verify_visibility_and_toggle(self, layout):
        self.change_auto(False)
        self.select("#reading-layout", layout)
        index = self.recovery[layout]
        self.choose_article(index)
        self.wait(lambda: self.js("document.querySelector('#reading-pane').hasAttribute('data-paged')") ==
                  (layout == "columns"), f"layout {layout}")
        self.change_auto(True)
        self.wait_states("error", *RECOVERY_BLOCKS)
        headline, subtitle, (body, cached) = self.articles[index]
        self.change_auto(False)
        self.change_auto(True)
        self.wait_states("done", *RECOVERY_BLOCKS, 1)
        for block, source in zip(RECOVERY_BLOCKS, (headline, subtitle, body)):
            assert self.fake.count(source) == 2, (layout, source, self.fake.count(source))
            assert self.translated_text(block) == self.fake.render("hy", source)
        key = self.app.ReaderWindow.cache_key(cached, "hy")
        assert self.window.store.translation(key) == "原有译文"
        assert self.window.store.translation_versions(key)["candidate"] == "候选译文"
        assert self.fake.count(cached) == 0
        assert self.js('!document.querySelector(\'[data-compare-translation="1"]\').hidden')
        print(f"PASS {layout}: visible title, standfirst, and body recover via OFF/ON; review cache preserved", flush=True)

        progression = self.progression[layout]
        self.choose_article(progression)
        sources = self.articles[progression][2]
        self.wait(lambda: self.fake.count(sources[0]) > 0, f"first visible {layout} paragraph")
        self.pump(0.35)
        assert self.fake.count(sources[-1]) == 0, "Offscreen paragraph translated before navigation"
        if layout == "stacked":
            self.js("const scroller = document.querySelector('#reading-pane'); scroller.scrollTop = scroller.scrollHeight; true")
            self.wait(lambda: self.fake.count(sources[-1]) > 0, "stacked scroll reaches last paragraph")
        else:
            first_page = self.js("document.querySelector('#reading-page-counter').textContent")
            unseen = [source for source in sources if not self.fake.count(source)]
            self.click("#reading-page-next")
            self.wait(lambda: self.js("document.querySelector('#reading-page-counter').textContent") != first_page,
                      "advance a column spread")
            self.wait(lambda: any(self.fake.count(source) for source in unseen), "new translation on the next spread")
        print(f"PASS {layout}: navigation translates newly visible paragraphs", flush=True)

    def verify_retry_limits(self):
        transient = self.articles[self.transient][2][0]
        self.fake.fail(transient, retryable=True, times=len(self.retry_delays))
        self.choose_article(self.transient)
        self.wait_states("done", 0)
        max_attempts = 1 + len(self.retry_delays)
        assert self.fake.count(transient) == max_attempts

        persistent, fatal = self.articles[self.exhausted][2]
        self.fake.fail(persistent, retryable=True, times=max_attempts + 3)
        self.fake.fail(fatal, retryable=False)
        self.choose_article(self.exhausted)
        self.wait(lambda: self.fake.count(persistent) >= max_attempts, "consume the transient retry budget")
        self.wait_states("error", 0, 1)
        self.pump(max(self.retry_delays) + 0.35)
        assert self.fake.count(persistent) == max_attempts
        assert self.fake.count(fatal) == 1
        self.click('[data-retry="1"]')
        self.wait_states("done", 1)
        assert self.fake.count(fatal) == 2
        print("PASS transient retry succeeds; persistent failures stop; fatal failures only retry manually", flush=True)

    def verify_cancellation(self):
        for mode, index in self.cancellation.items():
            source = self.articles[index][2][0]
            self.fake.fail(source, retryable=True)
            self.choose_article(index)
            self.change_auto(True)
            self.wait_states("error", 0)
            assert self.fake.count(source) == 1, mode
            if mode == "off":
                self.change_auto(False)
            elif mode == "article":
                self.choose_article(self.neutral)
            elif mode == "engine":
                self.select("#translation-engine", "argos")
                self.wait(lambda: self.window.engine == "argos", "change engine")
                self.wait_states("done", 0)
                assert self.fake.count(source, "argos") == 1
            else:
                self.click("#toc-cover")
                self.wait(lambda: self.window.showing_cover, "show the cover")
            self.pump(max(self.retry_delays) + 0.25)
            assert self.fake.count(source) == 1, mode
            key = self.app.ReaderWindow.cache_key(source, "hy")
            assert not self.window.store.translation(key), mode
            if mode == "article":
                other_source = self.articles[self.neutral][2][0]
                self.wait_states("done", 0)
                assert self.translated_text(0) == self.fake.render("hy", other_source)
            if mode == "engine":
                assert self.translated_text(0) == self.fake.render("argos", source)
                self.choose_article(self.neutral)
                self.select("#translation-engine", "hy")
                self.wait(lambda: self.window.engine == "hy", "restore Hy engine")
        print("PASS waiting retries canceled by auto OFF, article change, engine switch, or cover", flush=True)

    def run_cases(self):
        try:
            self.window = self.wait(lambda: self.reader.window, "GTK window")
            self.wait(lambda: self.js("document.querySelector('#cover-image')?.naturalWidth"), "EPUB cover")
            for layout in ("stacked", "columns"):
                self.verify_visibility_and_toggle(layout)
            self.verify_retry_limits()
            self.verify_cancellation()
        except Exception:
            self.failed = True
            traceback.print_exc()
        finally:
            if self.reader.window is not None:
                self.reader.window.destroy()
            self.reader.quit()
        return False

    def run(self):
        self.prepare()
        self.glib.timeout_add(100, self.run_cases)
        result = self.reader.run(["lingua-translation-recovery", str(self.issue)])
        return 1 if self.failed else result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--isolated-display", action="store_true", help="confirm use of a separate X display")
    args = parser.parse_args()
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not args.isolated_display or not os.environ.get("DISPLAY") or not bus or str(runtime / "bus") in bus:
        parser.error("Use an isolated session: dbus-run-session -- xvfb-run -a /usr/bin/python3 -B "
                     "tests/gui_translation_recovery.py --isolated-display")

    default_app_dir = Path(__file__).resolve().parents[1] / "issue_reader"
    app_dir = Path(os.environ.get("LINGUA_TEST_APP_DIR", default_app_dir)).resolve()
    if not all((app_dir / name).is_file() for name in ("app.py", "reader.html", "translate.py")):
        parser.error(f"Expected app.py, reader.html, and translate.py in {app_dir}")
    with tempfile.TemporaryDirectory(prefix="lingua-translation-recovery-") as directory:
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
        if not hasattr(app, "AUTO_RETRY_DELAYS"):
            parser.error(f"No automatic retry policy in application under test at {app_dir}")
        app.APP_ID = f"local.issue.Reader.RecoveryQA{uuid.uuid4().hex}"
        print(f"Testing Lingua from {app_dir}", flush=True)
        return SmokeTest(app, GLib, profile).run()


if __name__ == "__main__":
    raise SystemExit(main())
