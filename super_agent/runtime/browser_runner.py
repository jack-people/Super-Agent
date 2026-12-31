"""Standalone program for the offline browser image. No host-side Playwright dependency."""
import base64
import io
import json
import mimetypes
import time
from datetime import datetime, timedelta, timezone
from functools import partial, wraps
from types import BuiltinMethodType
from pathlib import Path
import sys
import unittest
from urllib.parse import quote, unquote, urlsplit

ORIGIN = "https://project.invalid"
# Playwright's virtual clock supplies an empty Performance timeline. Bracket
# its init script on every navigation, before application code runs. Only
# resource queries use Chromium's live buffer. Keep virtual time and marks.
_SAVE_TIMELINE = "window.__saNativeTimeline = window.performance;"
_RESTORE_RESOURCES = """(() => {
    const native = window.__saNativeTimeline;
    delete window.__saNativeTimeline;
    const clock = window.performance;
    if (!(native instanceof Performance) || native === clock)
        throw new Error('Unable to isolate the browser resource timeline');
    const byType = clock.getEntriesByType.bind(clock);
    const byName = clock.getEntriesByName.bind(clock);
    const all = clock.getEntries.bind(clock);
    const merge = (entries, resources) => entries.filter(e => e.entryType !== 'resource')
        .concat(resources).sort((a, b) => a.startTime - b.startTime);
    clock.getEntriesByType = type => type === 'resource' ? native.getEntriesByType(type) : byType(type);
    clock.getEntriesByName = (name, type) => {
        if (type === 'resource') return native.getEntriesByName(name, type);
        if (type !== undefined) return byName(name, type);
        return merge(byName(name), native.getEntriesByName(name, 'resource'));
    };
    clock.getEntries = () => merge(all(), native.getEntriesByType('resource'));
    clock.clearResourceTimings = native.clearResourceTimings.bind(native);
    clock.setResourceTimingBufferSize = native.setResourceTimingBufferSize.bind(native);
})();"""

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





def adapt_listeners(emitter):
    """Playwright stores its wrapper on the callback. Builtins are read-only.

    Use the same writable callable for registration and removal. Forward all
    arguments and exceptions, leaving the generated test and its checks intact.
    """
    callbacks = {}

    def listener(value):
        if isinstance(value, BuiltinMethodType):
            return callbacks.setdefault(value, partial(value))
        return value

    def adapt(method):
        @wraps(method)
        def call(*args, **kwargs):
            return method(*map(listener, args), **{k: listener(v) for k, v in kwargs.items()})
        return call

    for name in ("on", "once", "remove_listener"):
        setattr(emitter, name, adapt(getattr(emitter, name)))


class ObservationGap(Exception):
    """Acquisition problem. Never use this for an observed value mismatch."""


def contract_field(page, ref, subjects, recipe, audit, index):
    if not ref.startswith("@"):
        return page.locator(ref)
    spec = subjects[ref]
    exact = page.get_by_role(spec["role"], name=spec["name"], exact=True)
    # No selector hint can supply a missing approved identity. Distinguish
    # that from a stale hint for a valid target, without choosing by value.
    count = exact.count()
    if count == 0:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        try:
            exact.wait_for(state="visible", timeout=1000)
        except PlaywrightTimeout:
            pass
        count = exact.count()
    if count != 1 or not exact.is_visible():
        audit["identity_gap"] = dict(index=index, matches=count)
        raise ObservationGap(f"{ref} has no unique visible role and name")
    hint = recipe["bindings"][ref]
    if hint == "role":
        return exact
    # A narrower binding must still denote the independently identified object.
    candidate = page.locator(hint)
    try:
        matches = candidate.count() == 1 and candidate.and_(exact).count() == 1
    except Exception as exc:
        raise ObservationGap(f"{ref} selector failed: {type(exc).__name__}") from exc
    if not matches:
        raise ObservationGap(f"{ref} binding conflicts with approved identity")
    return exact


def element_address(field):
    return field.evaluate("""el => {
        const path = [];
        for (let n = el; n && n.parentNode; n = n.parentElement)
            path.unshift(Array.from(n.parentNode.children).indexOf(n));
        return path.join('/');
    }""")


def witnessed_click(page, details, start, address):
    page.evaluate("0")
    clicks = [d for d in details[start:] if d[0] == "click"]
    return len(clicks) == 1 and address in clicks[0][5]


def prepare_scene(page, details, audit, action, target):
    if page.get_by_role(target["role"], name=target["name"], exact=True).count():
        return
    spec = action["subject"]
    entry = page.get_by_role(spec["role"], name=spec["name"], exact=True)
    if entry.count() != 1 or not entry.is_visible() or not entry.is_enabled():
        return  # The actual steps might still reach the target unaided.
    address = element_address(entry)
    start = len(details)
    entry.click(timeout=3000)
    if not witnessed_click(page, details, start, address):
        raise ObservationGap("unverified entry action")
    audit["preparation"] = dict(action, event="click", missing_before=True)


def run_setup(page, details, action, loaded):
    """Execute data-only preparation separately from the protected event stream."""
    op = action["op"]
    if op == "snapshot":
        return page.evaluate("""() => ({html: document.documentElement.outerHTML,
            width: innerWidth, height: innerHeight, elements: Array.from(document.querySelectorAll('*'),
              el => ({id: el.id, box: el.getBoundingClientRect().toJSON()}))})""")
    if op == "input":
        # Only the input domain is exposed. No script evaluation or access to the oracle.
        session = page.context.new_cdp_session(page)
        try:
            return session.send("Input." + action["method"], action["params"])
        finally:
            session.detach()
    if op == "wait":
        page.wait_for_timeout(action["ms"])
        return
    if op == "fixture":
        name, path = action["object"], action["file"]
        if path not in loaded:
            if page.evaluate("key => key in window", name):
                raise ValueError("fixture collides with page global")
            page.add_script_tag(url="/" + quote(path))
            loaded[path] = name
        if loaded[path] != name:
            raise ValueError("unexpected fixture object")
        return page.evaluate("""async ([key, method, args]) => {
            const owner = Object.getOwnPropertyDescriptor(window, key)?.value;
            const fn = owner && Object.getOwnPropertyDescriptor(owner, method)?.value;
            if (typeof fn !== 'function') throw Error("missing fixture API");
            return await Reflect.apply(fn, owner, args);
        }""", [name, action["method"], action["args"]])
    if op == "press":
        start = len(details)
        page.keyboard.press(action["input"])
        page.evaluate("0")
        if not any(d[0] == "keydown" and d[2] == action["input"] for d in details[start:]):
            raise ValueError("missing setup key")
        return
    field = page.get_by_role(action["role"], name=action["name"], exact=True)
    if op == "read":
        return {"text": field.inner_text, "value": field.input_value, "visible": field.is_visible,
                "count": field.count, "enabled": field.is_enabled, "checked": field.is_checked}[action["field"]]()
    field.wait_for(state="visible")
    address = element_address(field)
    start = len(details)
    if op == "click":
        field.click()
        if not witnessed_click(page, details, start, address):
            raise ValueError("missing setup click")
    elif op == "fill":
        field.fill(action["input"])
        if (field.input_value() != action["input"] or
                not any(d[0] == "input" and address in d[5] for d in details[start:])):
            raise ValueError("missing setup input")
    elif op != "visible":
        raise ValueError("unknown preparation")


def live_setup(page, details, audit, request, loaded):
    """Run the generator in an empty, offline browser context, never in the product or host."""
    action = request["preparation"]
    stop = action["index"]
    target = None if "driver" in action else request["subjects"].get(request["steps"][stop].get("target"))
    start = request["first"]
    evidence = audit["preparation"]
    context = page.context.browser.new_context(offline=True, service_workers="block")
    try:
        context.route("**/*", lambda route: route.abort())
        controller = context.new_page()
        controller.evaluate("""([source, trial]) => {
            const factory = (0, eval)('(' + source + '\\n)');
            window.stream = factory(trial);
        }""", [action.get("driver") or action["program"], request["trial"]])
        result = None
        for index in range(start, stop + 1):
            while True:
                part = controller.evaluate("async data => await window.stream.next(data)", result)
                result = None
                if part["done"]:
                    if part.get("value") is not None:
                        raise ValueError("only the host may decide the outcome")
                    return
                if part["value"] == "next":
                    if index == stop:
                        raise ValueError("finish the program before the protected target")
                    break
                item = part["value"]
                if not isinstance(item, dict) or "before" in item:
                    raise ValueError("yield an operation without before, or 'next'")
                item["before"] = index + 1
                validate_actions([item], start, stop, target, request["fixtures"])
                value = run_setup(page, details, item, loaded)
                evidence["actions"].append(item)
                evidence["executed"] += 1
                result = dict(value=value, time=page.evaluate("performance.now()"))
            yield
    finally:
        context.close()


def contract_trace(page, details, audit, values):
    """Execute approved operations without importing any generated test code."""
    raw = sys.argv[3]
    if raw == "@request":
        raw = Path(".sa-contract-request.json").read_text(encoding="utf-8")
    request = json.loads(raw)
    extended = isinstance(request, dict)
    steps = request["steps"] if extended else request
    subjects = request["subjects"] if extended else {}
    recipe = request["recipe"] if extended else {}
    action = request.get("preparation") if extended else None
    setup, loaded, program = [], {}, None
    if action and action.get("source") == "verifier":
        setup = action.get("actions", [])
        audit["preparation"] = dict(action, actions=[], executed=0)
        if "program" in action or "driver" in action:
            program = live_setup(page, details, audit, request, loaded)
    elif action:
        prepare_scene(page, details, audit, action, subjects[steps[action["index"]]["target"]])
    started = None
    for index, step in enumerate(steps):
        if program is not None and request["first"] <= index <= action["index"]:
            try:
                next(program)
            except StopIteration:
                program = None
                if not audit["preparation"]["executed"]:
                    raise ObservationGap("empty program: yield an operation or use the default recipe")
            except Exception as exc:
                raise ObservationGap(f"program at step {index+1}: {type(exc).__name__}: {str(exc)[:110]}") from exc
        for item in setup:
            if item["before"] == index + 1:
                try:
                    run_setup(page, details, item, loaded)
                except Exception as exc:
                    raise ObservationGap(f"preparation {item['op']} failed at {index+1}: {type(exc).__name__}")
                audit["preparation"]["actions"].append(item)
                audit["preparation"]["executed"] += 1
        op = step["op"]
        field = contract_field(page, step["target"], subjects, recipe, audit, index) if "target" in step else None
        if op in ("no_external", "no_errors"):
            values.append(None)  # closed after the last operation
            continue
        if op == "screenshot":
            data = page.screenshot(type="jpeg", quality=75, timeout=5000)
            audit["screens"][str(index)] = base64.b64encode(data).decode("ascii")
            values.append(True)
            continue
        if op == "loaded":
            path = step["path"]
            ok = path in audit["loaded"]
            if ok and recipe["resources"] == "timeline":
                present = page.evaluate("""path => performance.getEntriesByType('resource')
                    .some(e => new URL(e.name).origin === location.origin &&
                               new URL(e.name).pathname === path)""", path)
                if not present:
                    raise ObservationGap("Resource timeline unavailable despite successful response")
            values.append(ok)
            continue
        if op == "count":
            values.append(field.count())
            continue
        if op == "elapsed_ms":
            values.append((time.monotonic_ns() - started) / 1_000_000)
            continue
        if field is not None:
            if field.count() != 1:
                raise ValueError("ambiguous or missing field")
            if op != "visible" and not field.is_visible():
                raise ValueError("hidden field")
        if op in ("text", "number", "visible", "value"):
            value = (field.input_value() if op == "value" else
                     field.is_visible() if op == "visible" else field.inner_text())
            values.append(float(value) if op == "number" else value)
            continue
        address = None
        if field is not None and step["target"].startswith("@"):
            address = element_address(field)
        start = len(details)
        started = time.monotonic_ns()
        if op == "click":
            field.click()
            event = "click"
        elif op == "fill":
            field.fill(step["input"])
            event = "input"
        elif op in ("press", "down", "up"):
            getattr(page.keyboard, op)(step["input"])
            event = "keyup" if op == "up" else "keydown"
        else:
            raise ValueError("unknown operation")
        page.evaluate("0")
        matching = [d for d in details[start:] if d[0] == event]
        if len(matching) != 1:
            raise ValueError("missing trusted input")
        if address is not None:
            if address not in matching[0][5]:
                raise ValueError("wrong input identity")
            matching[0][1] = [step["target"][1:]]
        elif field is not None and step["target"][1:] not in matching[0][1]:
            raise ValueError("wrong input target")
        if field is not None and op == "fill" and field.input_value() != step["input"]:
            raise ValueError("wrong input")
        values.append(matching[0][:5])
    if not extended:
        return values
    page.screenshot(timeout=5000)
    for i, step in enumerate(steps):
        if step["op"] == "no_external":
            values[i] = not audit["external"]
        if step["op"] == "no_errors":
            values[i] = not audit["errors"]
    audit["complete"] = True
    return dict(values=values, observations=audit)


def scene_clicks(browser, details, subject):
    """Match trusted clicks against the DOM at capture time, before handlers can change it."""
    count = 0
    # Never execute the captured markup. Render it only for accessible-name resolution.
    with browser.new_context(java_script_enabled=False, offline=True, service_workers="block") as isolated:
        isolated.route("**/*", lambda route: route.abort())
        replica = isolated.new_page()
        for event in details:
            if event[0] != "click":
                continue
            replica.set_content(event[6], wait_until="domcontentloaded")
            target = replica.get_by_role(subject["role"], name=subject["name"], exact=True)
            if target.count() == 1 and element_address(target) in event[5]:
                count += 1
    return count


def exercise(context, entry, mode):
    scene = globals().get("REQUIRED_SCENE")
    problems = []
    events = []
    details = []
    scripts = set()
    context.route("**/*", serve)
    audit = dict(external=0, errors=0, loaded=[], requests=[], screens={})

    def track(url):
        parsed = urlsplit(url)
        local = f"{parsed.scheme}://{parsed.netloc}" == ORIGIN
        if not local:
            audit["external"] += 1
        if len(audit["requests"]) < 128:
            audit["requests"].append(parsed.path[:160] if local else "<external>")

    def socket_request(socket):
        track(socket.url)
        socket.close()

    context.route_web_socket("**/*", socket_request)
    if mode == "contract":
        context.on("request", lambda req: track(req.url))
        def console(msg):
            if msg.type == "error":
                audit["errors"] += 1
        context.on("console", console)
    context.set_default_timeout(5000)
    context.on("weberror", lambda error: problems.append("pageerror: " + str(error.error)[:200]))

    def finished(request):
        response = request.response()
        if response and response.ok and response.url.startswith(ORIGIN + "/"):
            path = urlsplit(response.url).path
            if path not in audit["loaded"] and len(audit["loaded"]) < 256 and len(path) <= 512:
                audit["loaded"].append(path)

    if mode == "contract":
        context.on("requestfinished", finished)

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
        def record(event):
            if event["name"] == "recordInput":
                data = json.loads(event["payload"])
                details.append(data)
                events.append(data[0])

        session.on("Runtime.bindingCalled", record)
        session.send("Page.addScriptToEvaluateOnNewDocument", {
            "worldName": "verifier",
            "source": "const captureScene = " + json.dumps(bool(scene)) + ";\n" + """function position(el) {
                const path = [];
                for (let n = el; n && n.parentNode; n = n.parentElement)
                    path.unshift(Array.from(n.parentNode.children).indexOf(n));
                return path.join('/');
            }
            for (const type of ['click','keydown','keyup','input','pointerdown','touchstart','wheel'])
                addEventListener(type, e => { if(e.isTrusted) recordInput(JSON.stringify(
                    [type, e.composedPath().map(n => n.id).filter(Boolean), e.key || '',
                     !!e.repeat, performance.now(), e.composedPath().filter(n => n instanceof Element)
                         .map(position), captureScene && type === 'click' ? document.documentElement.outerHTML : null])); }, true);""",
        })
    def load_entry():
        page.goto(ORIGIN + "/" + quote(entry), wait_until="load", timeout=15000)
        page.evaluate("document.fonts.ready.then(() => true)")

    virtual_time = False
    resource_gap = False

    def use_virtual_time():
        # Install before the new document schedules any timers. Keep the same
        # isolated origin, trusted input observer and error reporting.
        nonlocal virtual_time, resource_gap
        if virtual_time or events:
            raise RuntimeError("Choose virtual time once, before any test input")
        virtual_time = True
        page.goto("about:blank")
        start = datetime.now(timezone.utc)
        context.add_init_script(_SAVE_TIMELINE)
        page.clock.install(time=start)
        context.add_init_script(_RESTORE_RESOURCES)
        page.clock.pause_at(start + timedelta(seconds=5))
        if needs_resources:
            resource_gap = resource_channel_unavailable(context, ORIGIN)
        load_entry()
        print("Verifier clock paused before entry load", file=sys.stderr)
        return page.clock

    load_entry()
    if mode == "contract":
        prefix = []
        try:
            values = contract_trace(page, details, audit, prefix)
        except ObservationGap as exc:
            audit["errors"] += len(problems)
            print(json.dumps(dict(gap=str(exc), prefix=prefix, observations=audit), allow_nan=False))
            return 0
        if problems:
            return 1
        print(json.dumps(values, allow_nan=False))
        return 0
    if mode == "startup":
        if problems:
            print(*problems[:3], sep="\n", file=sys.stderr)
            return 1
        return 0

    import runpy
    adapt_listeners(page)
    adapt_listeners(context)
    source = Path("_sa_independent_case.py").read_text(encoding="utf-8")
    needs_resources = bool(list(resource_reads(source))) or "self.resource_names(" in source
    diagnose, bind_role, pending_reads = target_observer(page, events)
    def names():
        native = native_resources(page)
        if not resource_gap and native != page.evaluate("performance.getEntriesByType('resource').map(e => e.name)"):
            raise RuntimeError("Unverified observation identity: resource records disagree")
        return native
    definitions = runpy.run_path("_sa_independent_case.py")
    suite = unittest.TestSuite()
    if callable(definitions.get("verify")):
        def verify_page():
            import inspect
            outcome = definitions["verify"](page)
            if outcome is False or inspect.isawaitable(outcome) or inspect.isgenerator(outcome) or inspect.isasyncgen(outcome):
                raise AssertionError("verify(page) must complete its checks on the synchronous page")
        suite.addTest(unittest.FunctionTestCase(verify_page))
    for item in definitions.values():
        if isinstance(item, type) and issubclass(item, unittest.TestCase) and item is not unittest.TestCase:
            for test in unittest.defaultTestLoader.loadTestsFromTestCase(item):
                test.page = page
                test.use_virtual_time = use_virtual_time
                test.observed_role = bind_role
                test.resource_names = names
                suite.addTest(test)
    report = io.StringIO()
    result = unittest.TextTestRunner(stream=report, verbosity=2).run(suite)
    print("\n=== Super-Agent outer unittest report ===", file=sys.stderr)
    print(report.getvalue(), file=sys.stderr)
    if not result.wasSuccessful() and not problems:
        try:
            proof = diagnose(result, resource_gap=resource_gap)
            if proof:
                print("SA_TARGET " + json.dumps(proof), file=sys.stderr)
        except Exception:
            # Diagnosis must never replace the original exception.
            pass
    if problems:
        print(*problems[:3], sep="\n", file=sys.stderr)
        return 1
    if not result.wasSuccessful() or result.expectedFailures or not result.testsRun or result.skipped:
        return 1 if not result.wasSuccessful() or result.expectedFailures else 0

    # Wait for a paint and any pending page errors before attesting to execution.
    page.screenshot(timeout=5000)
    size = page.viewport_size
    if mode == "interaction" and not events:
        problems.append("No real user input was observed during the interaction case")
    if pending_reads:
        problems.append("Unverified observation identity: missing same-document read after real input")
    if scene:
        witnessed = scene_clicks(context.browser, details, scene["subject"])
        if witnessed < scene["repeat"]:
            problems.append("Missing real click on the approved target in the supplemental scenario")
    if problems:
        print(*problems[:3], sep="\n", file=sys.stderr)
        return 1
    print("Loaded scripts:", sorted(scripts)[:10], "Input types:", sorted(set(events)), file=sys.stderr)
    if scene:
        print(f"SCENE_OK clicks={witnessed}", file=sys.stderr)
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
