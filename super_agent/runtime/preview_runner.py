"""Run only in a fresh offline browser image. Never import the submitted project."""
import json
from pathlib import Path
import sys

ORIGIN = "https://console.invalid"


def inspect_preview(page, data):
    """Use the shipped dialog, request handler and iframe, with synthetic offline responses."""
    dashboard = Path("dashboard.html").read_text(encoding="utf-8")
    startup = "  refresh();\n  setInterval(refresh, 3000);"
    if dashboard.count(startup) != 1:
        raise RuntimeError("dashboard startup")
    dashboard = dashboard.replace(startup, """
  state.status = {authenticated:true};
  openReview({id:'sample',digest:'snapshot',title:'Preview'}, 'run');""")
    failures = []

    def route(req):
        request = req.request
        if request.url == ORIGIN + "/" and request.method == "GET":
            return req.fulfill(content_type="text/html; charset=utf-8", headers=data["headers"], body=dashboard)
        if request.url == ORIGIN + "/preview-frame" and request.method == "GET":
            return req.fulfill(content_type="text/html; charset=utf-8", headers=data["frame_headers"],
                               body=Path("preview.html").read_bytes())
        if request.url == ORIGIN + "/api/tasks/sample/delivery" and request.method == "POST":
            body = request.post_data_json
            if body == {"action": "list", "digest": "snapshot"}:
                return req.fulfill(json={"entries": [data["page"]["entry"]], "runnable": True})
            if body == {"action": "run", "path": data["page"]["entry"], "digest": "snapshot"}:
                return req.fulfill(json=data["page"])
        failures.append("resource")
        return req.abort()

    page.context.route("**/*", route)
    page.on("pageerror", lambda _: failures.append("script"))
    page.set_default_timeout(8000)
    page.goto(ORIGIN + "/")
    page.get_by_role("button", name="启动预览", exact=True).click()
    note = page.locator("#review-panel [data-preview]")
    if note.get_attribute("data-preview") != "loaded":
        return "resource"
    element = page.locator("#review-panel iframe")
    frame = element.element_handle().content_frame()
    if (element.get_attribute("sandbox") != "allow-scripts" or frame.url != ORIGIN + "/preview-frame"
            or frame.evaluate("self.origin") != "null"):
        return "isolation"
    page.wait_for_timeout(300)
    if failures:
        return failures[0]
    visible = frame.evaluate("""() => {
      const visible = el => el.checkVisibility({opacityProperty:true, visibilityProperty:true}) &&
        el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0;
      return [...document.body.querySelectorAll('*')].some(el => visible(el) &&
        (el.matches('canvas,svg,video,img,input,button,textarea,select') ||
          [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()) ||
          getComputedStyle(el).backgroundImage !== 'none')) ||
        [...document.body.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    }""")
    if not visible:
        return "blank"
    # Smoke-test actual input delivery. Product-specific assertions remain the
    # responsibility of the independent verifier, not the dashboard.
    canvas = frame.locator("canvas:visible").first
    interaction = "focus"
    body = frame.locator("body")
    text = body.inner_text()
    if canvas.count() and any(s in text.lower() for s in ("空格", "press space", "spacebar")):
        before = canvas.screenshot()
        canvas.click()
        page.keyboard.press("Space")
        interaction = "space"
    else:
        element.focus()
        page.keyboard.press("Tab")
    page.wait_for_timeout(350)
    if failures or note.get_attribute("data-preview") != "loaded" or frame.is_detached():
        return failures[0] if failures else "resource"
    if interaction == "space" and body.inner_text() == text and canvas.screenshot() == before:
        return "input"
    if interaction == "space" and not canvas.evaluate("""c => {
      const ctx = c.getContext('2d');
      if (!ctx || c.width * c.height > 4000000) return true;
      return ctx.getImageData(0,0,c.width,c.height).data.some((x,i) => i%4 === 3 && x);
    }"""):
        return "blank"
    page.get_by_role("button", name="停止预览", exact=True).click()
    element.wait_for(state="detached")
    return interaction


def main():
    sys.path.insert(0, "/opt/web-browser")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as engine:
        with engine.chromium.launch(executable_path="/usr/bin/chromium-headless-shell") as browser:
            # The opaque frame already forbids workers. Playwright's worker
            # shim reads navigator.serviceWorker and throws in that very frame.
            context = browser.new_context(offline=True, viewport={"width": 1366, "height": 768})
            result = inspect_preview(context.new_page(), json.loads(Path("bundle.json").read_bytes()))
            print(json.dumps({"preview": result}))


if __name__ == "__main__":
    main()
