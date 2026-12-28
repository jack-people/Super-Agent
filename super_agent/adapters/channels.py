"""Production outbound notification channels (Local Sink, GitHub, Feishu, Generic Webhook).

- `LocalSinkChannel` (`local_sink`): default local JSONL audit sink (`<state_dir>/notifications.jsonl`).
- `GitHubNotificationChannel` (`github` / alias `github_stub`): posts structured Markdown comments
  to GitHub Issues/PRs (`github:owner/repo#123`) or commits (`github:owner/repo@sha:<sha>`), embedding
  an invisible `<!-- super-agent:dedupe:... -->` self-loop guard marker.
- `FeishuNotificationChannel` (`feishu` / alias `feishu_stub`): posts Feishu interactive cards with
  optional official HMAC-SHA256 webhook signature (`timestamp` + `sign`) and JSON error-code verification.
- `WebhookNotificationChannel` (`webhook` / alias `webhook_template`): posts signed JSON envelopes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

from .. import __version__
from ..ports.channels import DeliveryReceipt

_GITHUB_ISSUE_THREAD_RE = re.compile(r"^github:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
_GITHUB_SHA_THREAD_RE = re.compile(r"^github:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@sha:([0-9a-fA-F]{7,40})$")
_USER_AGENT = f"Super-Agent/{__version__}"


class LocalSinkChannel:
    """Default local audit sink for restrained proactive reports."""

    name = "local_sink"

    def __init__(self, state_dir: Path | None = None):
        self.sink_path = (Path(state_dir) / "notifications.jsonl") if state_dir else None

    def deliver(self, delivery: dict[str, Any]) -> DeliveryReceipt:
        if self.sink_path is not None:
            self.sink_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "delivery_id": delivery["id"],
                "milestone": delivery["milestone"],
                "ticket_id": delivery.get("ticket_id"),
                "thread_id": delivery.get("thread_id"),
                "dedupe_key": delivery["dedupe_key"],
                "rendered_body": delivery["rendered_body"],
                "created_at": delivery["created_at"],
            }
            with self.sink_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return DeliveryReceipt(delivered=True, external_ref=f"local:{delivery['id']}", detail="recorded in local sink")


class WebhookNotificationChannel:
    """Signed JSON webhook notification channel.

    Reads `SUPER_AGENT_OUTBOUND_WEBHOOK_URL` and optional `SUPER_AGENT_OUTBOUND_WEBHOOK_SECRET`.
    """

    name = "webhook"

    def __init__(self, url: str = "", secret: str = "", timeout: float = 10.0):
        self.url = url or os.environ.get("SUPER_AGENT_OUTBOUND_WEBHOOK_URL", "").strip()
        self.secret = secret or os.environ.get("SUPER_AGENT_OUTBOUND_WEBHOOK_SECRET", "").strip()
        self.timeout = float(timeout)

    def send_request(self, url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
        req_headers = {"User-Agent": _USER_AGENT}
        req_headers.update(headers)
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                err_body = ""
            finally:
                exc.close()
            return exc.code, err_body

    def deliver(self, delivery: dict[str, Any]) -> DeliveryReceipt:
        if not self.url:
            raise RuntimeError(f"SUPER_AGENT_OUTBOUND_WEBHOOK_URL is not configured for {self.name}")
        body = (delivery.get("payload_json") or "{}").encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": _USER_AGENT,
            "X-Super-Agent-Dedupe-Key": str(delivery.get("dedupe_key") or ""),
        }
        if self.secret:
            sig = hmac.new(self.secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Super-Agent-Signature"] = f"sha256={sig}"
        status, resp_body = self.send_request(self.url, headers, body)
        if 200 <= status < 300:
            return DeliveryReceipt(delivered=True, external_ref=f"http:{status}", detail=resp_body[:200])
        return DeliveryReceipt(delivered=False, detail=f"webhook status {status}: {resp_body[:200]}")


class WebhookChannelTemplate(WebhookNotificationChannel):
    """Backward-compatible alias for `webhook_template`."""

    name = "webhook_template"


class GitHubNotificationChannel(WebhookNotificationChannel):
    """GitHub Issue / PR / Commit comment writer with self-loop guard marker.

    Reads token from `token_env` (default `SUPER_AGENT_GITHUB_TOKEN`).
    """

    name = "github"

    def __init__(
        self,
        token: str = "",
        api_base: str = "https://api.github.com",
        timeout: float = 10.0,
        token_env: str = "SUPER_AGENT_GITHUB_TOKEN",
    ):
        super().__init__(timeout=timeout)
        self.token = token or os.environ.get(token_env, "").strip()
        self.token_env = token_env
        self.api_base = api_base.rstrip("/")

    def deliver(self, delivery: dict[str, Any]) -> DeliveryReceipt:
        payload = json.loads(delivery.get("payload_json") or "{}")
        thread_key = str(payload.get("thread_key") or "")

        issue_match = _GITHUB_ISSUE_THREAD_RE.match(thread_key)
        sha_match = _GITHUB_SHA_THREAD_RE.match(thread_key) if not issue_match else None
        if not issue_match and not sha_match:
            return DeliveryReceipt(
                delivered=True,
                external_ref="skipped:non-github-thread",
                detail="thread_key is not a GitHub issue/PR or commit target",
            )
        if not self.token:
            raise RuntimeError(f"{self.token_env} is not configured for {self.name}")

        if issue_match:
            repo_full, number = issue_match.group(1), issue_match.group(2)
            api_url = f"{self.api_base}/repos/{repo_full}/issues/{number}/comments"
            target_ref = f"github:{repo_full}#{number}"
        else:
            repo_full, sha = sha_match.group(1), sha_match.group(2)
            api_url = f"{self.api_base}/repos/{repo_full}/commits/{sha}/comments"
            target_ref = f"github:{repo_full}@{sha}"

        markdown = payload.get("github_markdown") or delivery["rendered_body"]
        dedupe_key = str(delivery.get("dedupe_key") or delivery.get("id") or "")
        comment_body = f"{markdown}\n\n<!-- super-agent:dedupe:{dedupe_key} -->"
        body = json.dumps({"body": comment_body}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": _USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        status, resp_body = self.send_request(api_url, headers, body)
        if 200 <= status < 300:
            comment_id = ""
            try:
                parsed = json.loads(resp_body)
                if isinstance(parsed, dict) and parsed.get("id") is not None:
                    comment_id = f":comment-{parsed['id']}"
            except ValueError:
                pass
            return DeliveryReceipt(delivered=True, external_ref=f"{target_ref}{comment_id}", detail=resp_body[:200])
        return DeliveryReceipt(delivered=False, detail=f"GitHub API status {status}: {resp_body[:200]}")


class GitHubCommentChannelTemplate(GitHubNotificationChannel):
    """Backward-compatible alias for `github_stub`."""

    name = "github_stub"


def compute_feishu_sign(timestamp: str, secret: str) -> str:
    """Compute official Feishu/Lark custom bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class FeishuNotificationChannel(WebhookNotificationChannel):
    """Feishu / Lark custom bot interactive card channel with optional HMAC signing.

    Reads `SUPER_AGENT_FEISHU_WEBHOOK_URL` and optional `SUPER_AGENT_FEISHU_WEBHOOK_SECRET`.
    """

    name = "feishu"

    def __init__(self, webhook_url: str = "", secret: str = "", timeout: float = 10.0, *, report_chat=""):
        super().__init__(
            url=webhook_url or os.environ.get("SUPER_AGENT_FEISHU_WEBHOOK_URL", "").strip(),
            secret=secret or os.environ.get("SUPER_AGENT_FEISHU_WEBHOOK_SECRET", "").strip(),
            timeout=timeout,
        )
        self.report_chat = report_chat
        if report_chat:
            from .feishu import FeishuAppClient
            self.report_client = FeishuAppClient()

    def deliver(self, delivery: dict[str, Any]) -> DeliveryReceipt:
        payload = json.loads(delivery.get("payload_json") or "{}")
        card = payload.get("feishu_card") or {}
        if self.report_chat and payload.get("report_chat") == self.report_chat:
            ref = self.report_client.send_report(self.report_chat, card, delivery["dedupe_key"])
            if ref is not None:
                return DeliveryReceipt(delivered=True, external_ref=ref)
            # Webhook success normally returns no ID. Give a usable offline alternative.
            content = card["elements"][0]["content"]
            card["elements"][0]["content"] = (
                "请 @ 应用机器人。仅一份待答时以「1、」开头作答，多项目可发送「回复【项目名】答案」。"
                "\n\n" + content.partition("\n\n")[2])
        if not self.url:
            raise RuntimeError(f"SUPER_AGENT_FEISHU_WEBHOOK_URL is not configured for {self.name}")
        body_obj: dict[str, Any] = {
            "msg_type": "interactive",
            "card": card,
        }
        if self.secret:
            ts = str(int(time.time()))
            body_obj["timestamp"] = ts
            body_obj["sign"] = compute_feishu_sign(ts, self.secret)
        card_body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": _USER_AGENT}
        status, resp_body = self.send_request(self.url, headers, card_body)
        if 200 <= status < 300:
            try:
                parsed = json.loads(resp_body) if resp_body.strip() else {}
                if isinstance(parsed, dict):
                    code = parsed.get("code", parsed.get("StatusCode", 0))
                    if code not in (0, None):
                        return DeliveryReceipt(delivered=False, detail=f"Feishu error code {code}: {resp_body[:200]}")
                    data = parsed.get("data")
                    if isinstance(data, dict) and isinstance(data.get("message_id"), str):
                        return DeliveryReceipt(delivered=True, external_ref=data["message_id"])
            except ValueError:
                pass
            return DeliveryReceipt(delivered=True, external_ref=f"feishu:{status}", detail=resp_body[:200])
        return DeliveryReceipt(delivered=False, detail=f"Feishu status {status}: {resp_body[:200]}")


class FeishuCardChannelTemplate(FeishuNotificationChannel):
    """Backward-compatible alias for `feishu_stub`."""

    name = "feishu_stub"


def create_channels_from_config(config, state_dir: Path | None = None) -> list[Any]:
    from .feishu import FeishuAppChannel
    timeout = float(getattr(config, "outbound_request_timeout", 10.0))
    api_base = getattr(config, "github_api_base", "https://api.github.com")
    token_env = getattr(config, "github_token_env", "SUPER_AGENT_GITHUB_TOKEN")
    mapping = {
        "local_sink": lambda: LocalSinkChannel(state_dir),
        "github": lambda: GitHubNotificationChannel(api_base=api_base, timeout=timeout, token_env=token_env),
        "github_stub": lambda: GitHubCommentChannelTemplate(api_base=api_base, timeout=timeout, token_env=token_env),
        "feishu": lambda: FeishuNotificationChannel(
            timeout=timeout, report_chat=next(iter(getattr(config, "feishu_report_replies", {}).values()), "")
            if getattr(config, "feishu_enabled", False) else ""),
        "feishu_app": FeishuAppChannel,
        "feishu_stub": lambda: FeishuCardChannelTemplate(timeout=timeout),
        "webhook": lambda: WebhookNotificationChannel(timeout=timeout),
        "webhook_template": lambda: WebhookChannelTemplate(timeout=timeout),
    }
    names = getattr(config, "outbound_channels", ("local_sink",))
    return [mapping[name]() for name in names if name in mapping]
