"""Shared trust boundary for both internal listeners. Never use proxy-derived peers."""
import hashlib
import hmac
import json
from http.cookies import CookieError, SimpleCookie

from ..domain.errors import UserError
from ..infrastructure.journal import label

MAX_BODY = 65536
PREVIEW_HEADERS = {
    "Content-Security-Policy": (
        "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' blob:; "
        "style-src 'unsafe-inline' blob:; img-src blob: data:; font-src blob: data:; "
        "media-src blob: data:; connect-src 'none'; worker-src 'none'; frame-src 'none'; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    ),
    "X-DNS-Prefetch-Control": "off",
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}


def direct_peer(headers, peer):
    if any(key.lower() == "forwarded" or key.lower().startswith("x-forwarded-") for key in headers):
        return ""
    return peer


def boundary_error(headers, port):
    expected = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if headers.get("Host", "").lower() not in expected:
        return "invalid Host; loopback access only"
    origin = headers.get("Origin")
    if origin and origin not in {f"http://{h}" for h in expected}:
        return "cross-origin request refused"
    site = headers.get("Sec-Fetch-Site")
    if site and site.strip().lower() not in {"same-origin", "none"}:
        return "cross-site request refused"
    return None


def body_length(headers, path=""):
    if headers.get("Transfer-Encoding"):
        raise UserError("Transfer-Encoding is not supported")
    try:
        size = int(headers.get("Content-Length", "-1"))
    except ValueError:
        raise UserError("invalid Content-Length") from None
    # The dashboard saves all 48 roles (up to 6000 characters each) together.
    # Allow JSON Unicode escapes as well as UTF-8 without enlarging event bodies.
    limit = {"/api/settings/skills": 2 * 1024 * 1024,
             "/api/settings/agent-flows": 4 * 1024 * 1024}.get(path, MAX_BODY)
    if size < 0 or size > limit:
        raise UserError(f"Content-Length must be between 0 and {limit}")
    if headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise UserError("Content-Type must be application/json")
    return size


class Access:
    def __init__(self, app, host, token, webhook_secret):
        self.app = app
        self.host = host
        self._token = token
        self._session = hmac.new(b"super-agent-session-v1", token.encode(), hashlib.sha256).hexdigest()
        self.webhook_secret = webhook_secret

    def valid_token(self, value):
        return isinstance(value, str) and bool(value) and hmac.compare_digest(value.encode(), self._token.encode())

    def cursor_tag(self, scope):
        data = json.dumps(scope, separators=(",", ":")).encode()
        return hmac.new(self._token.encode(), b"timeline:v1:" + data, hashlib.sha256).hexdigest()

    def error_message(self, exc):
        message = str(exc)
        if any(value and value in message for value in (self._token, self._session, self.webhook_secret)):
            return "invalid request"
        return label(message)

    def authenticated(self, headers):
        if self.valid_token(headers.get("X-Super-Agent-Token")):
            return True
        jar = SimpleCookie()
        try:
            jar.load(headers.get("Cookie", ""))
        except CookieError:
            return False
        cookie = jar.get("super_agent_session")
        return bool(cookie) and hmac.compare_digest(cookie.value.encode(), self._session.encode())

    def loopback(self, peer):
        return self.host == "127.0.0.1" and peer == "127.0.0.1"

    def local_dashboard(self, path, peer):
        if not self.loopback(peer) or not self.app.engine.config.local_dashboard_access:
            return False
        if path in ("/api/status", "/api/dependencies", "/api/route-traces", "/api/logs", "/api/events", "/api/sidebar/delete",
                    "/api/settings/tokens", "/api/settings/models", "/api/settings/model-library",
                    "/api/settings/advanced", "/api/settings/agent-flows",
                    "/api/settings/extensions", "/api/settings/plugins", "/api/settings/hooks",
                    "/api/settings/extensions/check", "/api/settings/hooks/history",
                    "/api/settings/skills", "/api/settings/agent-test"):
            return True
        if path == "/api/receipts" or path.startswith("/api/receipts/"):
            return True
        if path == "/api/timeline" or path.startswith("/api/timeline/") or path.endswith("/stream"):
            return True
        if path in ("/api/projects", "/api/projects/register", "/api/projects/delete", "/api/fs/dirs", "/api/fs/pick") or path.startswith("/api/recovery/"):
            return True
        parts = path.split("/")
        return (len(parts) == 5 and parts[1:3] == ["api", "tasks"]
                and parts[4] in ("cancel", "pause", "resume", "retry", "delivery"))

    def session_cookie_header(self, clear: bool = False) -> str:
        if clear:
            return "super_agent_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        return f"super_agent_session={self._session}; HttpOnly; SameSite=Strict; Path=/"

    def signed(self, headers, raw):
        expected = "sha256=" + hmac.new(self.webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(headers.get("X-Hub-Signature-256", "").encode(), expected.encode())
