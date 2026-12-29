"""One-off role trials with a bounded in-memory file set and no external tool access."""
from dataclasses import replace
import hashlib
import json
import time
import uuid

from .. import agent_flows, model_management as models
from ..application.context_builder import redact_sensitive_text
from ..domain.errors import UserError
from ..domain.mandates import effective_permission_ceiling
from ..tools import create_tool_registry
from ..tools.builtin.filesystem import safe_tool_path
from .model_worker import ModelWorkerError, run_tool_loop, worker_chat
from .role_session import RoleSession
from .worker_budget import BudgetExceeded


class ScratchFiles:
    names = ("list_files", "read_file", "write_file", "edit_file")

    def __init__(self):
        self.files = {"README.md": "这是一次独立角色测试。所有文件仅保存在本次测试的内存中。\n"}

    def execute(self, name, args):
        path, error = safe_tool_path(args.get("path", ""), allow_root=name == "list_files")
        if error or name not in self.names:
            return '{"ok":false,"error":"Invalid scratch operation"}'
        if name == "list_files":
            return json.dumps({"ok": True, "files": [p for p in self.files if not path or p.startswith(path + "/")]})
        content = self.files.get(path)
        if name != "write_file" and content is None:
            return '{"ok":false,"error":"File not found"}'
        if name == "read_file":
            return json.dumps(dict(ok=True, content=content, sha256=hashlib.sha256(content.encode()).hexdigest()),
                              ensure_ascii=False)
        if name == "edit_file":
            old, new = args.get("old_text"), args.get("new_text")
            if (not isinstance(old, str) or not old or not isinstance(new, str) or content.count(old) != 1
                    or args.get("expected_sha256") != hashlib.sha256(content.encode()).hexdigest()):
                return '{"ok":false,"error":"Invalid edit or version conflict"}'
            content = content.replace(old, new, 1)
        else:
            content = args.get("content")
        if not isinstance(content, str) or len(content) > 16000 or len(self.files) >= 32:
            return '{"ok":false,"error":"Invalid or oversized content"}'
        self.files[path] = content
        return '{"ok":true}'


def run(app, data):
    from .direct_model_executor import _build_system_prompt

    config = app.engine.config
    agent_flows.available(config)
    if set(data) != {"agent", "prompt"} or not agent_flows._valid(data["prompt"], 4000):
        raise UserError("请填写角色和 1–4000 字的测试任务。")
    agent = data["agent"]
    agent_flows._validate({"agents": [agent], "flows": []})
    if not app.traffic.model_allowed("executor"):
        raise UserError("执行模型暂不可用。")
    limit = app.get_task_token_limit()
    if limit is None:
        raise UserError("任务额度不可用，无法开始测试。")
    started = time.monotonic()
    deadline = started + min(config.task_timeout or 90, 90)
    task = uuid.uuid4().hex
    grants = set(effective_permission_ceiling(config))
    scratch = ScratchFiles()
    tools = [tool.get_schema() for tool in create_tool_registry().list_tools()
             if tool.name in scratch.names and tool.required_permissions <= grants]
    with models.model_session(app.budget_dir, config, task, deadline=deadline, ledger=app.ledger) as ctx:
        default = ctx.choose("executor") if agent["provider"] == "inherit" else None
        node = agent_flows.resolve_agent(ctx, agent, default, data["prompt"], pin=False)
        role = RoleSession(node, app.budget_dir, tools, "workspace.write" in grants, scratch.execute)
        instruction, prompt = role.prompts(_build_system_prompt, data["prompt"])
        instruction += ("\n这是隔离测试，只有临时内存文件和已列出的工具可用，没有真实项目、命令或外部 MCP。"
                        "无法执行的操作请明确说明。")
        choice = node["choice"]
        try:
            client = models.worker_client(config, "executor", None, worker_chat, choice)
            budget = app.ledger.worker(task, replace(config, executor_task_tokens=limit), provider=choice["provider"])
            budget.with_token_default(agent_flows.DEFAULT_TASK_TOKENS)
            result = run_tool_loop(client=client, system_prompt=instruction, user_prompt=prompt,
                                   tools=role.schemas, execute_tool=role.dispatch, deadline=deadline, budget=budget,
                                   max_steps=min(config.executor_max_steps, 8),
                                   repeat_limit=config.executor_repeat_limit, stall_limit=config.executor_stall_limit)
        except (ModelWorkerError, OSError, BudgetExceeded) as exc:
            raise UserError("测试调用失败，请检查所选模型、连接和剩余额度。") from exc
    if role.failure:
        raise UserError(role.failure)
    status = result["status"]
    output = result.get("final_text") or ""
    if status == "completed" and agent["permission"] == "review":
        try:
            verdict = json.loads(output)
            if (not isinstance(verdict, dict) or type(verdict.get("passed")) is not bool
                    or not isinstance(verdict.get("feedback"), str) or not verdict["feedback"].strip()):
                raise ValueError()
        except ValueError:
            status = "invalid_review"
    return dict(status=status, model=choice, output=redact_sensitive_text(output, 12000),
                elapsed_ms=round((time.monotonic() - started) * 1000),
                prompt_tokens=result.get("prompt_tokens", 0), completion_tokens=result.get("completion_tokens", 0),
                **role.trace)
