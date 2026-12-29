"""Model gateway adapters for Slow Path evaluation across major LLM vendor APIs.

Supported providers via `HttpJsonModelGateway` (`evaluator_provider`):
1. `openai_compatible` (default): OpenAI, DeepSeek, 通义千问 DashScope, 硅基流动, 智谱 GLM, Kimi, Ollama, vLLM, OneAPI.
   - Auto-completes `/chat/completions` when a base URL like `https://api.deepseek.com/v1` is given.
   - Automatically retries without `response_format`/`temperature` on HTTP 400 (supports reasoning models like `deepseek-reasoner` / `o3-mini`).
2. `anthropic`: Anthropic Claude Messages API (`/v1/messages` with `x-api-key` and `anthropic-version`).
3. `gemini`: Google Gemini Developer API (`:generateContent` with `x-goog-api-key`).

Also strips `<think>...</think>` blocks and Markdown fences before JSON decoding.
"""
from __future__ import annotations

from ..infrastructure import capture
import json
import os
import re
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__
from ..ports.models import ALLOWED_SLOW_DECISIONS, SlowPathDecision, SlowPathInput

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_USER_AGENT = f"Super-Agent/{__version__}"
_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})


def chat_token_limit_field(url: str) -> str:
    """OpenAI requires the newer field. Compatible endpoints may only accept max_tokens."""
    return "max_completion_tokens" if urllib.parse.urlsplit(url).hostname == "api.openai.com" else "max_tokens"


class OutputTruncated(ValueError):
    """The provider stopped at the output limit, even if the prefix parses."""


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = _THINK_BLOCK_RE.sub("", text or "").strip()
    fenced = _FENCED_JSON_RE.search(cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Fallback: find the outermost balanced JSON object inside surrounding prose.
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Slow Path LLM output must decode to a JSON object")


def parse_slow_path_output(raw: dict[str, Any] | str | SlowPathDecision, default_model: str = "model-gateway") -> SlowPathDecision:
    """Parse and validate structured JSON returned by an LLM gateway."""
    if isinstance(raw, SlowPathDecision):
        data = {
            "decision": raw.decision,
            "reason": raw.reason,
            "model": raw.model or default_model,
            "confidence": raw.confidence,
            "requested_permissions": list(raw.requested_permissions),
            "clarification_prompt": raw.clarification_prompt,
            "structured_plan": raw.structured_plan,
            "final_answer": raw.final_answer,
            "subject": raw.subject,
        }
    elif isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str):
        data = _extract_json_object(raw)
    else:
        raise ValueError(f"Unsupported Slow Path output type: {type(raw).__name__}")

    # Older gateways still send decision. New models only propose an intent.
    actions = {"develop": "accepted", "update": "continued", "resume": "reopened",
               "question": "answered", "progress": "progress", "inspect": "inspect",
               "clarify": "clarify", "ignore": "ignored"}
    decision = actions.get(data["intent"]) if "intent" in data else data.get("decision")
    if "intent" in data and "decision" in data and data["decision"] != decision:
        raise ValueError("Conflicting router intent and legacy decision")
    if not isinstance(decision, str) or decision not in ALLOWED_SLOW_DECISIONS:
        raise ValueError(f"Invalid Slow Path decision: {decision!r}")

    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Slow Path decision requires a non-empty reason")
    subject = data.get("subject", "")
    if not isinstance(subject, str) or len(subject) > 120:
        raise ValueError("Slow Path subject must be a string of at most 120 characters")

    confidence = data.get("confidence", 0.0 if "intent" in data else 1.0)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not (0.0 <= float(confidence) <= 1.0):
        raise ValueError("Slow Path confidence must be a number between 0.0 and 1.0")

    req_perms = data.get("requested_permissions") or ()
    if not isinstance(req_perms, (list, tuple)) or any(not isinstance(p, str) for p in req_perms):
        raise ValueError("requested_permissions must be a list of strings")

    clarification = data.get("clarification_prompt") or ""
    if not isinstance(clarification, str):
        raise ValueError("clarification_prompt must be a string")

    plan = data.get("structured_plan") or ""
    if not isinstance(plan, str):
        raise ValueError("structured_plan must be a string")

    model = data.get("model") if isinstance(data.get("model"), str) and data.get("model").strip() else default_model

    answer = ""
    if decision == "answered":
        answer = data.get("final_answer")
        if not isinstance(answer, str):
            raise ValueError("answered requires a final_answer string")
        answer = _THINK_BLOCK_RE.sub("", answer).strip()
        if not answer or len(answer) > 2000 or re.search(r"</?(?:think|analysis|reasoning)\b", answer, re.IGNORECASE):
            raise ValueError("final_answer must contain only a bounded, non-empty user-facing answer")

    return SlowPathDecision(
        decision=decision,
        reason=reason.strip()[:500],
        model=model[:120],
        confidence=float(confidence),
        requested_permissions=tuple(req_perms),
        clarification_prompt=clarification.strip()[:1000],
        structured_plan=plan.strip()[:2000],
        final_answer=answer,
        subject=subject.strip(),
    )


class CallableModelGateway:
    """Adapter wrapping a Python function `(prompt_bundle, slow_input) -> dict | str | SlowPathDecision`."""

    def __init__(self, fn: Callable[[dict[str, Any], SlowPathInput], Any], model_name: str = "callable-gateway"):
        self._fn = fn
        self.model_name = model_name

    def evaluate_trigger(self, prompt_bundle: dict[str, Any], slow_input: SlowPathInput):
        return self._fn(prompt_bundle, slow_input)


class _VendorHttpError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"LLM vendor HTTP {status}")
        self.status = status
        self.body = body


class HttpJsonModelGateway:
    """Multi-vendor HTTP JSON gateway for OpenAI-compatible, Anthropic, and Gemini APIs."""

    def __init__(self, config):
        self.config = config
        self.provider = getattr(config, "evaluator_provider", "openai_compatible")
        self.endpoint = (config.evaluator_endpoint or "").strip()
        self.model_name = (config.evaluator_model or "unconfigured-llm").strip()
        self.api_key_env = config.evaluator_api_key_env
        self.timeout = float(config.evaluator_timeout)
        self.max_tokens = int(getattr(config, "evaluator_max_tokens", 1024))
        self.json_mode = bool(getattr(config, "evaluator_json_mode", True))

    def _resolve_url(self) -> str:
        base = self.endpoint.rstrip("/")
        parsed = urllib.parse.urlsplit(base)
        path = parsed.path.rstrip("/")
        if self.provider == "openai_compatible":
            if not path or path.endswith("/v1") or path.endswith("/compatible-mode/v1"):
                return f"{base}/chat/completions"
            return self.endpoint
        if self.provider == "anthropic":
            if not path:
                return f"{base}/v1/messages"
            if path.endswith("/v1"):
                return f"{base}/messages"
            return self.endpoint
        if self.provider == "gemini":
            if ":generateContent" in base:
                return self.endpoint
            model_enc = urllib.parse.quote(self.model_name, safe="")
            if path.endswith("/v1beta") or path.endswith("/v1"):
                return f"{base}/models/{model_enc}:generateContent"
            if not path:
                return f"{base}/v1beta/models/{model_enc}:generateContent"
            return self.endpoint
        return self.endpoint

    def _send_http_request(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> dict[str, Any]:
        req_headers = {"User-Agent": _USER_AGENT}
        req_headers.update(headers)
        for attempt in range(2):
            req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
            try:
                opener = urllib.request.urlopen
                if hasattr(self, "custom_key"):
                    from ..model_library import open_request
                    opener = open_request
                with capture.send(self, body) as attempt_log:
                    with opener(req, timeout=timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw)
                    if not isinstance(parsed, dict):
                        raise ValueError("LLM endpoint response is not a JSON object")
                    attempt_log.data = parsed
                    attempt_log.usage = parsed.get("usage") or parsed.get("usageMetadata")
                    if getattr(self, "usage_observer", None):
                        self.usage_observer(parsed.get("usage") or parsed.get("usageMetadata"))
                    return parsed
            except urllib.error.HTTPError as exc:
                try:
                    err_body = exc.read(2048).decode("utf-8", errors="replace")[:500]
                    # Keep the compatibility retry hint, never echo vendor error details.
                    hints = ("response_format", "temperature", "json_object", "unsupported")
                    err_body = "unsupported" if any(h in err_body.lower() for h in hints) else ""
                except Exception:
                    err_body = ""
                finally:
                    exc.close()
                if exc.code in _TRANSIENT_HTTP_CODES and attempt == 0 and not capture.postgres_accounting():
                    time.sleep(0.5)
                    continue
                raise _VendorHttpError(exc.code, err_body) from exc
        raise RuntimeError("LLM request failed after retry")

    def _build_request(
        self,
        prompt_bundle: dict[str, Any],
        api_key: str,
        *,
        strict_json: bool,
        max_tokens_override: int | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = self._resolve_url()
        max_tokens = int(max_tokens_override) if max_tokens_override is not None else self.max_tokens
        if self.provider == "anthropic":
            headers = {
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
            }
            if api_key:
                headers["x-api-key"] = api_key
            payload: dict[str, Any] = {
                "model": self.model_name,
                "max_tokens": max_tokens,
                "temperature": 0,
                "system": prompt_bundle["system_prompt"],
                "messages": [{"role": "user", "content": prompt_bundle["user_prompt"]}],
            }
            return url, headers, payload

        if self.provider == "gemini":
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["x-goog-api-key"] = api_key
            gen_cfg: dict[str, Any] = {"temperature": 0, "maxOutputTokens": max_tokens}
            if strict_json:
                gen_cfg["responseMimeType"] = "application/json"
            payload = {
                "systemInstruction": {"parts": [{"text": prompt_bundle["system_prompt"]}]},
                "contents": [{"role": "user", "parts": [{"text": prompt_bundle["user_prompt"]}]}],
                "generationConfig": gen_cfg,
            }
            return url, headers, payload

        # Default: openai_compatible
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": self.model_name,
            chat_token_limit_field(url): max_tokens,
            "messages": [
                {"role": "system", "content": prompt_bundle["system_prompt"]},
                {"role": "user", "content": prompt_bundle["user_prompt"]},
            ],
        }
        thinking = getattr(self.config, "evaluator_thinking", None)
        if thinking is not None:
            payload["thinking"] = {"type": "enabled" if thinking else "disabled"}
        if strict_json and thinking is not True:
            payload["temperature"] = 0
        if strict_json:
            payload["response_format"] = {"type": "json_object"}
        return url, headers, payload

    def _extract_response_content(self, response: dict[str, Any]) -> dict[str, Any] | str:
        # 1. OpenAI-compatible response
        choices = response.get("choices")
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                joined = "".join(part.get("text", "") for part in content if isinstance(part, dict))
                if joined.strip():
                    return joined

        # 2. Anthropic Messages API response
        content_blocks = response.get("content")
        if isinstance(content_blocks, list) and content_blocks:
            joined = "".join(
                block.get("text", "")
                for block in content_blocks
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if joined.strip():
                return joined

        # 3. Google Gemini generateContent response
        candidates = response.get("candidates")
        if isinstance(candidates, list) and candidates:
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            if isinstance(parts, list):
                joined = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                if joined.strip():
                    return joined

        # 4. Direct decision JSON object (custom gateway)
        if "decision" in response or "intent" in response:
            return response

        raise ValueError("Unrecognized LLM gateway response structure")

    @capture.transport
    def evaluate_trigger(self, prompt_bundle: dict[str, Any], slow_input: SlowPathInput) -> dict[str, Any] | str:
        if not self.endpoint:
            raise RuntimeError(
                "HttpJsonModelGateway endpoint is not configured; set config.evaluator_endpoint "
                "or inject a custom ModelGateway."
            )
        api_key = self.custom_key if hasattr(self, "custom_key") else os.environ.get(self.api_key_env, "").strip()
        limit = prompt_bundle.get("max_tokens_override")
        url, headers, payload = self._build_request(prompt_bundle, api_key, strict_json=self.json_mode,
                                                    max_tokens_override=limit)
        try:
            response = self._send_http_request(
                url,
                headers,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                self.timeout,
            )
        except _VendorHttpError as exc:
            # Reasoning models (e.g. deepseek-reasoner / o1 / o3) often return HTTP 400 when
            # `response_format` or `temperature` is supplied; retry once without them.
            if self.provider == "openai_compatible" and self.json_mode and exc.status == 400:
                lower = exc.body.lower()
                if any(tok in lower for tok in ("response_format", "temperature", "json_object", "unsupported")):
                    url2, headers2, payload2 = self._build_request(prompt_bundle, api_key, strict_json=False,
                                                                   max_tokens_override=limit)
                    response = self._send_http_request(
                        url2,
                        headers2,
                        json.dumps(payload2, ensure_ascii=False).encode("utf-8"),
                        self.timeout,
                    )
                else:
                    raise
            else:
                raise
        choice = (response.get("choices") or [{}])[0]
        candidate = (response.get("candidates") or [{}])[0]
        finish = choice.get("finish_reason") or candidate.get("finishReason") or response.get("stop_reason")
        usage = response.get("usage") or response.get("usageMetadata") or {}
        count = usage.get("completion_tokens", usage.get("output_tokens", usage.get("candidatesTokenCount")))
        prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached = prompt_details.get("cached_tokens", usage.get("cached_tokens"))
        if cached is None:
            cached = usage.get("prompt_cache_hit_tokens")
        meta = prompt_bundle.get("response_meta")
        if meta is not None:
            meta["finish"] = finish if finish in ("stop", "length", "MAX_TOKENS", "max_tokens", "STOP", "end_turn") else "other"
            if type(count) is int and count >= 0:
                meta["output_tokens"] = count
            meta["cached_prompt_tokens"] = int(cached) if isinstance(cached, (int, float)) else None
            meta["cache_tokens_known"] = isinstance(cached, (int, float))
        if finish in ("length", "MAX_TOKENS", "max_tokens"):
            raise OutputTruncated()
        return self._extract_response_content(response)

    @capture.transport
    def complete_text(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 384) -> str:
        """Lightweight plain-text completion used for semantic Thread summary compression."""
        if not self.endpoint:
            raise RuntimeError("HttpJsonModelGateway endpoint is not configured.")
        api_key = self.custom_key if hasattr(self, "custom_key") else os.environ.get(self.api_key_env, "").strip()
        bundle = {"system_prompt": system_prompt, "user_prompt": user_prompt}
        bounded_tokens = min(self.max_tokens, max(64, int(max_tokens)))
        url, headers, payload = self._build_request(
            bundle,
            api_key,
            strict_json=False,
            max_tokens_override=bounded_tokens,
        )
        response = self._send_http_request(
            url,
            headers,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            self.timeout,
        )
        raw = self._extract_response_content(response)
        if isinstance(raw, dict):
            return json.dumps(raw, ensure_ascii=False)
        return _THINK_BLOCK_RE.sub("", str(raw or "")).strip()
