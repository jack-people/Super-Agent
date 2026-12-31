"""Read a worker's total context capacity without sending prompts or generating tokens."""
from __future__ import annotations

from http.client import HTTPException
import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


# A conservative estimate for an unidentified deployment, not a guaranteed minimum.
UNKNOWN_WINDOW = 32_768
SAFETY_MARGIN = 256
_MAX_RESPONSE = 2 * 1024 * 1024
_WINDOW_FIELDS = ("context_window", "context_length", "loaded_context_length", "max_model_len",
                  "max_context_length", "context_window_tokens", "max_context_tokens")

# https://api-docs.deepseek.com/api/list-models/ (joint input + output limit).
# Only the official service has these aliases and documented deployment limits.
_DEEPSEEK_MODELS = {
    "deepseek-flash": "deepseek-flash",
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_models(url: str, key: str, timeout: float) -> dict:
    try:
        request = Request(url, headers={"Accept": "application/json"})
        if key:
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE + 1)
        if len(body) <= _MAX_RESPONSE:
            data = json.loads(body)
            if isinstance(data, dict):
                return data
    except HTTPError as exc:
        exc.close()
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return {}


def _window_from_list(payload: dict, model: str) -> int:
    """Use only exact model/instance matches. Never confuse output limits with windows."""
    rows = payload.get("data", payload.get("models"))
    if not isinstance(rows, list):
        return 0
    windows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "loaded_instances" in row:
            # LM Studio reports the model's theoretical maximum separately.
            instances = row["loaded_instances"]
            if isinstance(instances, list):
                for instance in instances:
                    if not isinstance(instance, dict) or model not in (row.get("key"), instance.get("id")):
                        continue
                    config = instance.get("config")
                    if isinstance(config, dict):
                        windows.append(config.get("context_length"))
            continue
        identifier = row.get("id", row.get("model", row.get("name")))
        # Ollama can add the default tag to the name returned by /api/ps.
        if identifier != model and not ("model" in row and "id" not in row
                                        and identifier == model + ":latest"):
            continue
        windows.extend(row.get(field) for field in _WINDOW_FIELDS)
    return min((n for n in windows if type(n) is int and 0 < n <= 2**31 - 1), default=0)


def _probe(client, parsed, model: str, alias: str | None) -> int:
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        return 0
    path = parsed.path.rstrip("/")
    if path and not path.endswith(("/v1", "/chat/completions")):
        return 0
    base = path.removesuffix("/chat/completions")
    routes = [base + "/models"]
    if base in ("", "/v1") and parsed.port in (1234, 11434):
        routes.insert(0, "/api/v1/models" if parsed.port == 1234 else "/api/ps")
    timeout = min(3.0, getattr(client, "timeout", None) or 3.0)
    for route in routes:
        url = parsed._replace(path=route, query="", fragment="").geturl()
        payload = _read_models(url, getattr(client, "api_key", ""), timeout)
        detected = _window_from_list(payload, model)
        if not detected and alias and alias != model:
            detected = _window_from_list(payload, alias)
        if detected:
            return detected
    return 0


def resolve_window(config, client=None) -> tuple[int, str]:
    """Resolve once per execution round. Offline settings construction performs no I/O."""
    configured = int(getattr(config, "context_provider_window_tokens", 0))
    if getattr(client, "profile_window", 0):
        return min(client.profile_window, configured or client.profile_window), "model_profile"
    if getattr(client, "provider", None) == "codex":
        window = client.context_window()
        if window and (not configured or window <= configured):
            return window, "codex_catalog" if client.requested_model else "codex_catalog_min"
        return (configured, "configured") if configured else (UNKNOWN_WINDOW, "fallback")
    from ...adapters.vendor_cli import VendorClient
    if isinstance(client, VendorClient):
        return (configured, "configured") if configured else (UNKNOWN_WINDOW, "fallback")
    model = (getattr(client, "model", "") or getattr(config, "executor_model", "")
             or getattr(config, "evaluator_model", "")).strip()
    # Never combine another endpoint's credentials with the worker URL.
    endpoint = getattr(client, "endpoint", "")
    address = endpoint or getattr(config, "executor_endpoint", "") or getattr(config, "evaluator_endpoint", "")
    try:
        parsed = urlsplit(address.strip())
        port = parsed.port
    except ValueError:
        return (configured, "configured") if configured else (UNKNOWN_WINDOW, "fallback")
    alias = None
    if parsed.scheme == "https" and parsed.hostname == "api.deepseek.com" and port in (None, 443):
        alias = _DEEPSEEK_MODELS.get(model)
    detected = 0
    if endpoint and model and getattr(config, "context_management_enabled", False):
        detected = _probe(client, parsed, model, alias)
    if detected and (not configured or detected <= configured):
        return detected, "provider_metadata"
    if not detected and alias and (not configured or configured > 1_048_576):
        return 1_048_576, "model_spec"
    if configured:
        return configured, "configured"
    return UNKNOWN_WINDOW, "fallback"
