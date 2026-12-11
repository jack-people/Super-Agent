"""GitHub webhook normalization with CI/PR support and cross-repository fork protection."""
from __future__ import annotations

import re
from typing import Any

from ..domain.errors import UserError

_MENTION_RE = re.compile(r"(?<![\w@])@super-agent\b", re.IGNORECASE)
_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out"})


def _is_mentioned(text: str) -> bool:
    return bool(_MENTION_RE.search(text or ""))


def _is_untrusted_pr_fork(pr_obj: Any, base_repository: str) -> bool:
    if not isinstance(pr_obj, dict):
        return False
    head = pr_obj.get("head")
    if not isinstance(head, dict):
        return False
    head_repo = head.get("repo")
    if head_repo is None:
        # Deleted fork repository is treated as untrusted external source.
        return True
    if not isinstance(head_repo, dict):
        return False
    head_full_name = head_repo.get("full_name")
    return bool(head_full_name and head_full_name != base_repository)


def github_event(payload: Any, delivery: str, event_type: str) -> dict[str, Any] | None:
    """Normalize supported GitHub webhook events, never trusting bot senders or fork code."""
    if not isinstance(payload, dict):
        raise UserError("GitHub payload must be an object")

    repo_obj = payload.get("repository", {})
    if not isinstance(repo_obj, dict):
        raise UserError("GitHub payload repository must be an object")
    repository = repo_obj.get("full_name")

    sender = payload.get("sender", {})
    if not isinstance(sender, dict):
        raise UserError("GitHub payload sender must be an object")
    actor = sender.get("login")

    # Bot output is never human authority, even if its login is on the allowlist.
    if sender.get("type") == "Bot":
        return None

    action = payload.get("action")
    kind: str | None = None
    text = ""
    thread_key: str | None = None
    untrusted_fork = False
    review_changes_requested = False

    if event_type == "issues" and action in ("opened", "reopened"):
        item = payload.get("issue") or {}
        if not isinstance(item, dict):
            raise UserError("GitHub issue payload must be an object")
        kind = "issue"
        text = f"{item.get('title') or ''}\n{item.get('body') or ''}".strip()
        number = item.get("number") or payload.get("number")
        if repository and number is not None:
            thread_key = f"github:{repository}#{number}"

    elif event_type in ("issue_comment", "pull_request_review_comment") and action == "created":
        comment = payload.get("comment") or {}
        if not isinstance(comment, dict):
            raise UserError("GitHub comment payload must be an object")
        kind = "comment"
        text = (comment.get("body") or "").strip()
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
        if pr and repository:
            untrusted_fork = _is_untrusted_pr_fork(pr, repository)
        number = issue.get("number") or pr.get("number") or payload.get("number")
        if repository and number is not None:
            thread_key = f"github:{repository}#{number}"

    elif event_type == "pull_request" and action in ("opened", "reopened"):
        pr = payload.get("pull_request") or {}
        if not isinstance(pr, dict):
            raise UserError("GitHub pull_request payload must be an object")
        kind = "issue"
        text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}".strip()
        if repository:
            untrusted_fork = _is_untrusted_pr_fork(pr, repository)
        number = pr.get("number") or payload.get("number")
        if repository and number is not None:
            thread_key = f"github:{repository}#{number}"

    elif event_type == "pull_request_review" and action == "submitted":
        review = payload.get("review") or {}
        pr = payload.get("pull_request") or {}
        if not isinstance(review, dict) or not isinstance(pr, dict):
            raise UserError("GitHub pull_request_review payload must be an object")
        state = str(review.get("state") or "").lower()
        body = (review.get("body") or "").strip()
        if state != "changes_requested" and not _is_mentioned(body):
            return None
        kind = "comment"
        review_changes_requested = state == "changes_requested"
        text = body or f"Pull request review submitted with state: {state}"
        if repository:
            untrusted_fork = _is_untrusted_pr_fork(pr, repository)
        number = pr.get("number") or payload.get("number")
        if repository and number is not None:
            thread_key = f"github:{repository}#{number}"

    elif event_type == "check_run" and action == "completed":
        cr = payload.get("check_run") or {}
        if not isinstance(cr, dict):
            raise UserError("GitHub check_run payload must be an object")
        conclusion = str(cr.get("conclusion") or "").lower()
        if conclusion not in _FAILURE_CONCLUSIONS:
            return None
        kind = "ci"
        output = cr.get("output") if isinstance(cr.get("output"), dict) else {}
        check_name = cr.get("name") or "check_run"
        out_title = output.get("title") or ""
        out_summary = output.get("summary") or ""
        head_sha = str(cr.get("head_sha") or "")[:12]
        text = f"CI check_run failed: {check_name} ({conclusion})"
        if out_title:
            text += f"\n{out_title}"
        if out_summary:
            text += f"\n{out_summary}"
        text = text.strip()

        prs = cr.get("pull_requests") if isinstance(cr.get("pull_requests"), list) else []
        pr_number = None
        for pr_item in prs:
            if isinstance(pr_item, dict):
                if repository and _is_untrusted_pr_fork(pr_item, repository):
                    untrusted_fork = True
                if pr_number is None and pr_item.get("number") is not None:
                    pr_number = pr_item.get("number")
        if repository:
            if pr_number is not None:
                thread_key = f"github:{repository}#{pr_number}"
            elif head_sha:
                thread_key = f"github:{repository}@sha:{head_sha}"

    elif event_type == "workflow_run" and action == "completed":
        wr = payload.get("workflow_run") or {}
        if not isinstance(wr, dict):
            raise UserError("GitHub workflow_run payload must be an object")
        conclusion = str(wr.get("conclusion") or "").lower()
        if conclusion not in _FAILURE_CONCLUSIONS:
            return None
        kind = "ci"
        wf_name = wr.get("name") or "workflow_run"
        head_branch = wr.get("head_branch") or ""
        head_sha = str(wr.get("head_sha") or "")[:12]
        html_url = wr.get("html_url") or ""
        head_repo = wr.get("head_repository") if isinstance(wr.get("head_repository"), dict) else {}
        if repository and head_repo.get("full_name") and head_repo.get("full_name") != repository:
            untrusted_fork = True

        text = f"CI workflow_run failed: {wf_name} ({conclusion})"
        if head_branch:
            text += f" on branch {head_branch}"
        if html_url:
            text += f"\nURL: {html_url}"
        text = text.strip()

        prs = wr.get("pull_requests") if isinstance(wr.get("pull_requests"), list) else []
        pr_number = None
        for pr_item in prs:
            if isinstance(pr_item, dict):
                if repository and _is_untrusted_pr_fork(pr_item, repository):
                    untrusted_fork = True
                if pr_number is None and pr_item.get("number") is not None:
                    pr_number = pr_item.get("number")
        if repository:
            if pr_number is not None:
                thread_key = f"github:{repository}#{pr_number}"
            elif head_sha:
                thread_key = f"github:{repository}@sha:{head_sha}"

    else:
        return None

    if not text:
        text = f"{event_type} ({action})"

    normalized: dict[str, Any] = {
        "source": "github",
        "external_id": delivery,
        "repository": repository,
        "actor": actor,
        "kind": kind,
        "text": text[:12000],
        "addressed": _is_mentioned(text),
    }
    if thread_key:
        normalized["thread_key"] = thread_key
    if untrusted_fork:
        normalized["untrusted_fork"] = True
    if review_changes_requested:
        normalized["review_changes_requested"] = True
    return normalized
