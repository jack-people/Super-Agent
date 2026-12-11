"""GitHub REST API inbound poller: lets a local loopback Super-Agent ingest GitHub events
(Issues, PRs, Comments, and failed Actions CI runs) without exposing a public webhook port.

Features:
- Conditional ETag (`If-None-Match`) requests so idle polls return 304 without burning quota.
- Deterministic `external_id` keys (`gh-poll:<kind>:<id>`) so repeated polls are 100% idempotent.
- Self-loop guard: ignores comments containing `<!-- super-agent:dedupe:` written by outbound reporting.
- Security parity with webhook intake: ignores Bot senders and flags cross-repo fork PRs/workflows.
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__
from ..domain.clock import now
from ..domain.errors import UserError
from .github import _FAILURE_CONCLUSIONS, _is_mentioned, _is_untrusted_pr_fork

SELF_COMMENT_MARKER = "<!-- super-agent:dedupe:"
_ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)$")


class GitHubRestClient:
    """Zero-dependency GitHub REST API client using urllib with ETag support."""

    def __init__(self, api_base: str = "https://api.github.com", token: str = "", timeout: float = 10.0):
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = float(timeout)

    def get_json(self, url: str, etag: str | None = None) -> tuple[int, Any, str | None]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Super-Agent/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if etag:
            headers["If-None-Match"] = etag

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                new_etag = resp.headers.get("ETag")
                return resp.status, json.loads(body) if body.strip() else None, new_etag
        except urllib.error.HTTPError as exc:
            try:
                if exc.code == 304:
                    return 304, None, etag
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                err_body = ""
            finally:
                exc.close()
            raise RuntimeError(f"GitHub API HTTP {exc.code}: {err_body}") from exc


class GitHubPoller:
    """Background + on-demand poller feeding normalized GitHub events into Engine.receive()."""

    def __init__(self, engine, config, client: GitHubRestClient | None = None):
        self.engine = engine
        self.config = config
        token = os.environ.get(config.github_token_env, "").strip()
        self.client = client or GitHubRestClient(
            api_base=config.github_api_base,
            token=token,
            timeout=config.github_request_timeout,
        )
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._etags: dict[str, str] = {}
        self._lock = threading.Lock()
        self._stats: dict[str, Any] = {
            "enabled": bool(config.github_polling_enabled),
            "repository": config.repository,
            "events": list(config.github_poll_events),
            "last_poll_at": None,
            "last_error": None,
            "total_polled": 0,
            "total_accepted": 0,
            "total_continued": 0,
            "total_reopened": 0,
            "total_ignored": 0,
            "total_rejected": 0,
            "total_duplicates": 0,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._stats)

    def _fetch_endpoint(self, path_and_query: str) -> Any:
        url = f"{self.client.api_base}{path_and_query}"
        etag = self._etags.get(url)
        code, data, new_etag = self.client.get_json(url, etag=etag)
        if new_etag:
            self._etags[url] = new_etag
        if code == 304:
            return None
        return data

    def _normalize_issue(self, item: dict[str, Any], repo: str) -> dict[str, Any] | None:
        if not isinstance(item, dict) or "pull_request" in item:
            return None
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        if user.get("type") == "Bot" or not user.get("login"):
            return None
        issue_id = item.get("id")
        number = item.get("number")
        if issue_id is None or number is None:
            return None
        text = f"{item.get('title') or ''}\n{item.get('body') or ''}".strip()
        if not text or SELF_COMMENT_MARKER in text:
            return None
        return {
            "source": "github",
            "external_id": f"gh-poll:issue:{issue_id}",
            "repository": repo,
            "actor": user["login"],
            "kind": "issue",
            "text": text[:12000],
            "addressed": _is_mentioned(text),
            "thread_key": f"github:{repo}#{number}",
        }

    def _normalize_pull(self, item: dict[str, Any], repo: str) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        if user.get("type") == "Bot" or not user.get("login"):
            return None
        pr_id = item.get("id")
        number = item.get("number")
        if pr_id is None or number is None:
            return None
        text = f"{item.get('title') or ''}\n{item.get('body') or ''}".strip()
        if not text:
            return None
        normalized: dict[str, Any] = {
            "source": "github",
            "external_id": f"gh-poll:pr:{pr_id}",
            "repository": repo,
            "actor": user["login"],
            "kind": "issue",
            "text": text[:12000],
            "addressed": _is_mentioned(text),
            "thread_key": f"github:{repo}#{number}",
        }
        if _is_untrusted_pr_fork(item, repo):
            normalized["untrusted_fork"] = True
        return normalized

    def _normalize_comment(self, item: dict[str, Any], repo: str) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        if user.get("type") == "Bot" or not user.get("login"):
            return None
        comment_id = item.get("id")
        body = (item.get("body") or "").strip()
        if comment_id is None or not body:
            return None
        # Never react to Super-Agent's own outbound comments (prevents infinite self-trigger loops).
        if SELF_COMMENT_MARKER in body:
            return None
        issue_url = str(item.get("issue_url") or "")
        match = _ISSUE_URL_NUM_RE.search(issue_url)
        thread_key = f"github:{repo}#{match.group(1)}" if match else None
        normalized: dict[str, Any] = {
            "source": "github",
            "external_id": f"gh-poll:comment:{comment_id}",
            "repository": repo,
            "actor": user["login"],
            "kind": "comment",
            "text": body[:12000],
            "addressed": _is_mentioned(body),
        }
        if thread_key:
            normalized["thread_key"] = thread_key
        return normalized

    def _normalize_workflow_run(self, item: dict[str, Any], repo: str) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        conclusion = str(item.get("conclusion") or "").lower()
        if conclusion not in _FAILURE_CONCLUSIONS:
            return None
        actor_obj = item.get("triggering_actor") or item.get("actor") or {}
        if not isinstance(actor_obj, dict) or actor_obj.get("type") == "Bot" or not actor_obj.get("login"):
            return None
        run_id = item.get("id")
        if run_id is None:
            return None

        untrusted_fork = False
        head_repo = item.get("head_repository") if isinstance(item.get("head_repository"), dict) else {}
        if head_repo.get("full_name") and head_repo.get("full_name") != repo:
            untrusted_fork = True

        prs = item.get("pull_requests") if isinstance(item.get("pull_requests"), list) else []
        pr_number = None
        for pr_item in prs:
            if isinstance(pr_item, dict):
                if _is_untrusted_pr_fork(pr_item, repo):
                    untrusted_fork = True
                if pr_number is None and pr_item.get("number") is not None:
                    pr_number = pr_item.get("number")

        head_sha = str(item.get("head_sha") or "")[:12]
        head_branch = item.get("head_branch") or ""
        wf_name = item.get("name") or "workflow"
        html_url = item.get("html_url") or ""
        text = f"CI workflow_run failed: {wf_name} ({conclusion})"
        if head_branch:
            text += f" on branch {head_branch}"
        if html_url:
            text += f"\nURL: {html_url}"

        normalized: dict[str, Any] = {
            "source": "github",
            "external_id": f"gh-poll:workflow:{run_id}",
            "repository": repo,
            "actor": actor_obj["login"],
            "kind": "ci",
            "text": text[:12000],
            "addressed": _is_mentioned(text),
        }
        if pr_number is not None:
            normalized["thread_key"] = f"github:{repo}#{pr_number}"
        elif head_sha:
            normalized["thread_key"] = f"github:{repo}@sha:{head_sha}"
        if untrusted_fork:
            normalized["untrusted_fork"] = True
        return normalized

    def poll_once(self) -> dict[str, Any]:
        repo = self.config.repository
        events_to_receive: list[dict[str, Any]] = []
        errors: list[str] = []

        poll_kinds = self.config.github_poll_events
        if "issues" in poll_kinds:
            try:
                data = self._fetch_endpoint(f"/repos/{repo}/issues?state=open&sort=updated&direction=desc&per_page=30")
                if isinstance(data, list):
                    for item in reversed(data):
                        ev = self._normalize_issue(item, repo)
                        if ev:
                            events_to_receive.append(ev)
            except Exception as exc:
                errors.append(f"issues: {exc}")

        if "pulls" in poll_kinds:
            try:
                data = self._fetch_endpoint(f"/repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=20")
                if isinstance(data, list):
                    for item in reversed(data):
                        ev = self._normalize_pull(item, repo)
                        if ev:
                            events_to_receive.append(ev)
            except Exception as exc:
                errors.append(f"pulls: {exc}")

        if "comments" in poll_kinds:
            try:
                data = self._fetch_endpoint(f"/repos/{repo}/issues/comments?sort=updated&direction=desc&per_page=30")
                if isinstance(data, list):
                    for item in reversed(data):
                        ev = self._normalize_comment(item, repo)
                        if ev:
                            events_to_receive.append(ev)
            except Exception as exc:
                errors.append(f"comments: {exc}")

        if "ci" in poll_kinds:
            try:
                data = self._fetch_endpoint(f"/repos/{repo}/actions/runs?status=completed&per_page=20")
                runs = data.get("workflow_runs") if isinstance(data, dict) else None
                if isinstance(runs, list):
                    for item in reversed(runs):
                        ev = self._normalize_workflow_run(item, repo)
                        if ev:
                            events_to_receive.append(ev)
            except Exception as exc:
                errors.append(f"ci: {exc}")

        summary = {
            "polled": len(events_to_receive),
            "accepted": 0,
            "continued": 0,
            "reopened": 0,
            "clarify": 0,
            "ignored": 0,
            "rejected": 0,
            "duplicates": 0,
            "errors": errors,
        }

        for ev in events_to_receive:
            try:
                res = self.engine.receive(ev)
                if res.get("duplicate"):
                    summary["duplicates"] += 1
                else:
                    dec = res.get("decision")
                    if dec in summary:
                        summary[dec] += 1
            except UserError as exc:
                # e.g. an edited issue/comment with same external_id but mutated body
                summary["errors"].append(f"{ev['external_id']}: {exc}")
            except Exception as exc:
                summary["errors"].append(f"{ev['external_id']}: {type(exc).__name__}: {exc}")

        with self._lock:
            self._stats["last_poll_at"] = now()
            self._stats["last_error"] = "; ".join(summary["errors"])[:500] if summary["errors"] else None
            self._stats["total_polled"] += summary["polled"]
            self._stats["total_accepted"] += summary["accepted"]
            self._stats["total_continued"] += summary["continued"]
            self._stats["total_reopened"] += summary["reopened"]
            self._stats["total_ignored"] += summary["ignored"]
            self._stats["total_rejected"] += summary["rejected"]
            self._stats["total_duplicates"] += summary["duplicates"]

        return summary

    def start(self) -> None:
        if not self.config.github_polling_enabled:
            return
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="super-agent-github-poller", daemon=False)
        self.thread.start()

    def close(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=max(2.0, min(self.config.github_poll_interval, 5.0) + 1.0))

    def _loop(self) -> None:
        # Run an initial poll promptly after startup, then wait github_poll_interval between cycles.
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                with self._lock:
                    self._stats["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
            if self.stop_event.wait(self.config.github_poll_interval):
                break
