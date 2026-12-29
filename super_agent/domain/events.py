import json
import re

from .errors import UserError


def clarification_from_plan(plan_json, reason):
    try:
        plan = json.loads(plan_json or "{}")
    except (TypeError, ValueError):
        return reason
    prompt = plan.get("clarification_prompt") if isinstance(plan, dict) else None
    return prompt if isinstance(prompt, str) and prompt.strip() else reason


def validate_event(data):
    if not isinstance(data, dict):
        raise UserError("event must be a JSON object")
    for key in ("source", "external_id", "repository", "actor", "kind", "text"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise UserError(f"{key} must be a non-empty string")
        limit = 12000 if key == "text" else 200
        if len(value) > limit:
            raise UserError(f"{key} exceeds {limit} characters")
    if data["source"] not in ("manual", "github", "feishu"):
        raise UserError("unsupported source")
    if data["kind"] not in ("issue", "comment", "ci"):
        raise UserError("unsupported event kind")
    if type(data.get("addressed")) is not bool:
        raise UserError("addressed must be boolean")
    result = {key: data[key] for key in ("source", "external_id", "repository", "actor", "kind", "text", "addressed")}
    if "agent_flow_id" in data:
        key = data["agent_flow_id"]
        if data["source"] != "manual" or not isinstance(key, str) or not re.fullmatch(
                r"(?:agent:)?[a-z][a-z0-9_-]{0,47}", key):
            raise UserError("只有手动任务可以选择已保存的工作流或角色。")
        result["agent_flow_id"] = key
    if "executor_provider" in data:
        provider = data["executor_provider"]
        if data["source"] != "manual" or not isinstance(provider, str) or not re.fullmatch(
                r"deepseek|codex|custom-[0-9a-f]{32}", provider):
            raise UserError("只有手动任务可以指定已配置的执行模型。")
        result["executor_provider"] = data["executor_provider"]
    thread_key = data.get("thread_key")
    if thread_key is not None:
        if not isinstance(thread_key, str) or not thread_key.strip() or len(thread_key) > 300:
            raise UserError("thread_key must be a non-empty string of at most 300 characters")
        result["thread_key"] = thread_key.strip()
    if data.get("feishu_parent_id") is not None:
        parent = data["feishu_parent_id"]
        if (data["source"] != "feishu" or not isinstance(parent, str)
                or not re.fullmatch(r"om_[A-Za-z0-9_-]{1,157}", parent)):
            raise UserError("invalid Feishu parent message ID")
        result["feishu_parent_id"] = parent
    for optional_bool in ("read_only", "untrusted_fork", "review_changes_requested"):
        if optional_bool in data and data[optional_bool] is not None:
            if type(data[optional_bool]) is not bool:
                raise UserError(f"{optional_bool} must be boolean")
            result[optional_bool] = data[optional_bool]
    for optional_str in ("project_id", "target_task_id", "choice_id"):
        if optional_str in data and data[optional_str] is not None:
            val = data[optional_str]
            if not isinstance(val, str) or not val.strip() or len(val) > 128 or "\x00" in val:
                raise UserError(f"{optional_str} must be a non-empty string of at most 128 characters")
            result[optional_str] = val.strip()
    if "expected_revision" in data and data["expected_revision"] is not None:
        rev = data["expected_revision"]
        if type(rev) is not int or rev < 0:
            raise UserError("expected_revision must be a non-negative integer")
        result["expected_revision"] = rev
    return result
