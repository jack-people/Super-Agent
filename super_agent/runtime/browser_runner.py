"""Standalone program for the offline browser image. No host-side Playwright dependency."""
import io
import mimetypes
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
import sys
import unittest
from urllib.parse import quote, unquote, urlsplit

ORIGIN = "https://project.invalid"
STATIC_TYPES = frozenset("""
    .html .htm .js .mjs .cjs .css .json .webmanifest .png .jpg .jpeg .webp .avif
    .gif .svg .ico .bmp .woff .woff2 .ttf .otf .wasm .mp3 .wav .ogg .mp4 .webm .txt
""".split())


def static_path(name):
    return (bool(name) and "\\" not in name and ":" not in name
            and not any(not part or part.startswith(".") for part in name.split("/"))
            and Path(name).name.lower() not in ("config.local.json", "package-lock.json")
            and Path(name).suffix.lower() in STATIC_TYPES)


def serve(route):
    # A synthetic origin lets modules, storage, fetch and relative paths work
    # without a listening socket or access to arbitrary files.
    url = urlsplit(route.request.url)
    if f"{url.scheme}://{url.netloc}" != ORIGIN or route.request.method not in ("GET", "HEAD"):
        return route.abort()
    name = unquote(url.path).removeprefix("/")
    if not name or name.endswith("/"):
        name += "index.html"
    path = Path(name)
    if not static_path(name) or not path.is_file() or Path.cwd() not in path.resolve().parents:
        return route.fulfill(status=404, body="")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if path.suffix in (".js", ".mjs", ".cjs"):
        mime = "text/javascript"
    return route.fulfill(body=path.read_bytes(), content_type=mime)


def track_assertions(test, observed):
    def counted(method):
        @wraps(method)
        def run(*args, **kwargs):
            value = method(*args, **kwargs)
            observed.add(method.__name__)
            return value
        return run

    for name in vars(unittest.TestCase):
        if name.startswith("assert") and callable(getattr(test, name)):
            setattr(test, name, counted(getattr(test, name)))


def exercise(context, entry, mode):
    problems = []
    events = []
    scripts = set()
    context.route("**/*", serve)
    context.route_web_socket("**/*", lambda socket: socket.close())
    context.set_default_timeout(5000)
    context.on("weberror", lambda error: problems.append("pageerror: " + str(error.error)[:200]))

    def check_asset(response):
        if response.status >= 400 and response.request.resource_type in ("document", "script", "stylesheet"):
            problems.append(f"HTTP {response.status} {urlsplit(response.url).path[:120]}")
        if response.ok and response.request.resource_type == "script" and response.url.startswith(ORIGIN + "/"):
            scripts.add(urlsplit(response.url).path[:120])

    context.on("response", check_asset)
    page = context.new_page()
    if mode != "startup":
        # Keep the input counter outside the delivered page's JS realm. Synthetic
        # dispatchEvent() and a page-defined binding cannot supply proof of input.
        session = context.new_cdp_session(page)
        session.send("Page.enable")
        session.send("Runtime.enable")
        session.send("Runtime.addBinding", {"name": "recordInput", "executionContextName": "verifier"})
        session.on("Runtime.bindingCalled", lambda event: events.append(event["payload"])
                   if event["name"] == "recordInput" and len(events) < 500 else None)
        session.send("Page.addScriptToEvaluateOnNewDocument", {
            "worldName": "verifier",
            "source": """for (const type of ['click','keydown','input','pointerdown','touchstart','wheel'])
                addEventListener(type, e => { if(e.isTrusted) recordInput(type); }, true);""",
        })
    def load_entry():
        page.goto(ORIGIN + "/" + quote(entry), wait_until="load", timeout=15000)
        page.evaluate("document.fonts.ready.then(() => true)")

    virtual_time = False

    def use_virtual_time():
        # Install before the new document schedules any timers. Keep the same
        # isolated origin, trusted input observer and error reporting.
        nonlocal virtual_time
        if virtual_time or events:
            raise RuntimeError("Choose virtual time once, before any test input")
        virtual_time = True
        page.goto("about:blank")
        start = datetime.now(timezone.utc)
        page.clock.install(time=start)
        page.clock.pause_at(start + timedelta(seconds=5))
        load_entry()
        print("Verifier clock paused before entry load", file=sys.stderr)
        return page.clock

    load_entry()
    if mode == "startup":
        if problems:
            print(*problems[:3], sep="\n", file=sys.stderr)
            return 1
        return 0

    import runpy
    definitions = runpy.run_path("_sa_independent_case.py")
    suite = unittest.TestSuite()
    observed = set()
    for item in definitions.values():
        if isinstance(item, type) and issubclass(item, unittest.TestCase) and item is not unittest.TestCase:
            for test in unittest.defaultTestLoader.loadTestsFromTestCase(item):
                test.page = page
                test.use_virtual_time = use_virtual_time
                track_assertions(test, observed)
                suite.addTest(test)
    report = io.StringIO()
    result = unittest.TextTestRunner(stream=report, verbosity=2).run(suite)
    print("\n=== Super-Agent outer unittest report ===", file=sys.stderr)
    print(report.getvalue(), file=sys.stderr)
    if not result.wasSuccessful() or not result.testsRun or result.skipped:
        return 1 if not result.wasSuccessful() else 0

    # Wait for a paint and any pending page errors before attesting to execution.
    page.screenshot(timeout=5000)
    size = page.viewport_size
    if mode == "interaction" and not events:
        problems.append("No real user input was observed during the interaction case")
    if not observed:
        problems.append("The browser test did not run any assertions")
    if problems:
        print(*problems[:3], sep="\n", file=sys.stderr)
        return 1
    print("Loaded scripts:", sorted(scripts)[:10], "Input types:", sorted(set(events)), file=sys.stderr)
    print(f"DOM_OK {size['width']}x{size['height']} events={len(events)}", file=sys.stderr)
    return 0


def main(entry, mode):
    sys.path.insert(0, "/opt/web-browser")
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
    except ImportError:
        print("Playwright unavailable in browser image", file=sys.stderr)
        return 127
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(executable_path="/usr/bin/chromium-headless-shell",
                                                 headless=True, timeout=15000)
        except Exception as exc:
            print(f"Chromium launch failed ({type(exc).__name__})", file=sys.stderr)
            return 127
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 800}, has_touch=True,
                                          service_workers="block", locale="zh-CN")
            try:
                return exercise(context, entry, mode)
            finally:
                context.close()
        except BrowserTimeout as exc:
            print(str(exc)[:500], file=sys.stderr)
            return 124
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
