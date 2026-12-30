"""Public diagnostics use fixed vocabulary. Never surface model, tool or exception text."""
import json
import re

from ..model_roles import LABELS

ALERTS = {
    "model_payment_required": ("模型账户计费异常", "检查模型服务的 API 余额和计费状态，恢复后再提交。"),
    "model_paused": ("模型调用暂停", "在模型调用中查看上次失败原因，等待冷却结束后再试。"),
    "model_service_unavailable": ("模型服务不可用", "检查模型连接、网络及服务状态。"),
    "docker_unavailable": ("Docker 不可用", "检查 Docker 服务是否启动，等待健康检查恢复。"),
    "opensandbox_unavailable": ("沙箱服务不可用", "检查沙箱服务和 Docker 是否正常运行。"),
    "dependency_probe_failed": ("依赖检查失败", "核对运行依赖及本机网络。"),
    "database_unavailable": ("数据库不可用", "检查数据库进程和连接状态，恢复前不要重复提交。"),
    "database_pressure": ("数据库连接紧张", "减少并发请求，检查数据库连接池。"),
    "schema_mismatch": ("数据库版本不匹配", "请管理员对照当前版本检查数据库迁移。"),
    "replication_unprotected": ("数据库复制保护异常", "请管理员检查主备连接和复制延迟。"),
    "budget_unconfirmed": ("有用量尚未确认", "对照服务方用量记录核账，未知用量不能按零计。"),
    "ledger_unavailable": ("用量账本不可用", "检查账本连接、版本和启用状态。"),
    "memory_review": ("有记忆待审核", "检查待审核的记忆来源和内容。"),
    "backlog": ("任务积压", "检查排队任务和可用 Worker，避免重复提交。"),
    "heartbeat_late": ("Worker 心跳延迟", "检查 Worker 是否仍在运行以及网络连接。"),
    "receipt_review": ("消息处理结果待核实", "先查看消息回执，核实执行结果后再操作。"),
    "job_review": ("后台作业待核实", "核对作业进度和产物，避免重复执行。"),
    "storage_low": ("磁盘空间不足", "释放存储空间，确认重要交付物已有备份。"),
    "storage_warning": ("磁盘空间偏低", "检查工作区和交付物占用。"),
    "storage_unavailable": ("无法检查磁盘", "检查存储挂载和访问权限。"),
    "delivery_quota_high": ("交付目录接近配额", "归档已验收的交付物或调整配额。"),
    "delivery_storage_blocked": ("交付存储受限", "检查磁盘可用空间及项目配额。"),
    "service_loop_stopped": ("后台服务停止", "检查相关服务进程及其启动日志。"),
    "coordinator_lost": ("协调器连接中断", "请管理员检查协调器及数据库连接。"),
    "monitor_failed": ("运行监控异常", "检查服务进程和数据库连接。"),
    "http_errors": ("接口错误增多", "核对最近失败请求和服务健康状态。"),
    "http_slow": ("接口响应变慢", "减少并发请求，检查数据库和服务负载。"),
}
for _code in ("journal_unavailable", "journal_incomplete", "journal_backlog", "journal_write_failures"):
    ALERTS[_code] = ("交互记录可能不完整", "检查数据库、日志写入和处理积压，勿凭缺失记录判定任务失败。")
for _code in ("concurrency_rejections", "quota_capacity_rejections", "rate_rejections", "queue_rejections"):
    ALERTS[_code] = ("请求超过服务容量", "降低请求频率或并发数，稍后重试。")
for _code in ("job_expired", "consumer_lease_expired", "inbox_lease_failures", "worker_lease_failures",
              "heartbeat_failures", "attempt_not_started", "delivery_export_quota_high", "delivery_export_usage_unknown"):
    ALERTS[_code] = ("后台处理需要检查", "请管理员按告警代码核对作业、服务心跳和资源配额。")

HTTP = {
    400: ("模型请求格式有误", "检查模型名称、参数及接口兼容性。"),
    401: ("模型身份验证失败", "检查模型连接使用的 API 密钥是否有效。"),
    402: ("模型账户余额不足或计费受限", "检查 API 账户余额和计费状态，恢复后再发送原需求。"),
    403: ("没有模型访问权限", "检查账户授权范围和模型权限。"),
    404: ("找不到模型或接口", "核对模型名称及服务地址。"),
    408: ("模型请求超时", "检查网络和模型服务，先核实请求状态。"),
    413: ("模型请求过大", "减少本轮输入或上下文长度后重试。"),
    422: ("模型参数无效", "核对模型支持的参数和输入格式。"),
    429: ("模型请求过于频繁", "降低并发或等待限流解除后重试。"),
}
TOOLS = set(("tasks status files read run list_files read_file write_file read_artifact get_diff edit_file "
             "apply_patch search_text run_command run_check plan_read memory_load update_task_state "
             "step_complete verification.run").split())
ROUTE_CODES = set(("gate interaction subscription rules model custom duplicate recovery worker control "
                   "work fresh inspect progress mixed update question pause release resume restart cancel manage "
                   "answered accepted rejected ignored clarify continued reopened invalid_response unavailable "
                   "ambiguous rules_fallback other").split())
ROUTE_CODES.update(f"tool.{tool}{suffix}" for tool in TOOLS | {"unknown"} for suffix in ("", ".failed"))


def parsed(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError, RecursionError):
        return {}


def alert(code, resolved=False):
    name, advice = ALERTS.get(code, ("服务告警", "请检查服务运行状态和相关依赖。"))
    return dict(title=name, code=code if code in ALERTS else "service_alert",
                advice=advice if not resolved else "本次告警已解除，请以最新调用结果为准。")


def _http(status):
    return HTTP.get(status, ("模型服务暂时不可用", "检查服务状态，稍后重试。") if status >= 500
                    else ("模型服务拒绝了请求", "检查模型配置和请求参数。"))


def _diagnose_model(item, details):
    http = details.get("http_status")
    previous = details.get("previous_http_status")
    kind = details.get("error_type")
    if type(http) is int and 400 <= http < 600:
        item["code"] = f"HTTP {http}"
        item["reason"], item["advice"] = _http(http)
    elif kind == "SendDeferred":
        item.update(reason="请求在发送前被拦截，本次未调用模型。", advice="请检查服务状态及此前的失败记录，稍后重试。")
        seconds = details.get("retry_after")
        if type(seconds) is int and 0 < seconds <= 86400:
            item["reason"] += f"提交时仍需等待 {seconds} 秒。"
        if type(previous) is int and 400 <= previous < 600:
            reason, item["advice"] = _http(previous)
            item["reason"] += f"此前收到 HTTP {previous}，{reason}。"
    elif kind == "BudgetExceeded":
        item.update(reason="本地用量预算不足", advice="核对任务预算、当日限额及未确认用量。")
    elif kind in ("TimeoutError", "ConnectionError", "URLError", "ConnectionResetError"):
        item.update(reason="模型连接中断或超时", advice="检查网络和模型服务，先确认是否已产生用量。")
    elif kind == "InvalidToolArguments":
        item.update(reason="模型返回的工具参数格式错误，整组操作均未执行。",
                    advice="查看后续步骤是否已恢复。如仍失败，请将大文件拆分为多次写入。")
    elif kind in ("OutputTruncated", "ModelOutputTruncated"):
        item.update(reason="模型输出达到长度限制", advice="缩小本次输出范围，或核对模型输出上限。")
    elif item["status"] == "blocked":
        item.update(reason="模型调用被拦截", advice="检查服务状态、调用限制和本地预算。")
    else:
        item.update(reason="未取得可用的模型结果", advice="检查模型连接和输出格式，先核实用量再重试。")


def model(item, row, details):
    role = row["legacy_role"]
    name = row["model_version"] or ""
    item.update(title=LABELS.get(role, "模型请求"), attempt=row["attempt_no"] or 0,
                elapsed_ms=row["elapsed_ms"], inputs=row["input_tokens"], outputs=row["output_tokens"])
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}", name) and not re.search(
            r"(?i)sk-|gh[pousr]_|github_pat_|token|secret|://|AIza|AKIA|[a-zA-Z0-9]{32}", name):
        item["model"] = name
    if item["problem"]:
        _diagnose_model(item, details)


def route(item, row):
    plan = parsed(row["plan_json"])
    trace = plan.get("route")
    trace = trace if isinstance(trace, dict) else {}

    def code(value):
        return value if isinstance(value, str) and value in ROUTE_CODES else ""
    item.update(title="路由决策", intent=code(plan.get("intent")), decision=code(row["decision"]),
                proposed=code(trace.get("proposed", plan.get("proposal"))),
                matched_rule=code(trace.get("matched_rule")), fallback=code(trace.get("fallback_reason")))
    if isinstance(trace.get("candidates"), list):
        item["candidates"] = [code(path) for path in trace["candidates"][:12] if code(path)]
    for key in ("decision_ms", "model_calls", "subscription_count"):
        value = trace.get(key)
        if type(value) in (int, float) and 0 <= value < 10**10:
            item[key] = value
    if row["kind"] == "router.rejected":
        item.update(reason="请求未通过受理检查", advice="核对操作身份、项目授权和请求来源。")
    elif item["fallback"]:
        item.update(reason="路由采用了备用判断", advice="核对模型调用与最终决策是否符合预期。")
    draft = plan.get("requirements")
    if isinstance(draft, dict) and draft.get("status") == "invalid":
        item.update(problem=True, status="blocked", reason="需求分析未产生可确认的报告",
                    advice="查看同一请求的模型调用。若模型已成功返回，请检查输出格式。")


TOOL_ERRORS = {
    "NO_EXECUTION_BOOK": ("此任务未使用分步执行书", "按已确认的需求报告执行，分步计划读取仅适用于新版执行书。"),
    "PERMISSION_DENIED": ("工具缺少操作权限", "检查任务授权范围，请管理员核对权限。"),
    "PATH_NOT_ALLOWED": ("目标路径超出授权范围", "请在项目允许的目录内操作。"),
    "INVALID_ARGUMENTS": ("工具参数无效", "核对工具要求的参数和输入格式。"),
    "TOOL_NOT_FOUND": ("所需工具不可用", "请管理员检查工具是否已安装并启用。"),
    "TIMEOUT": ("工具执行超时，结果尚未确认", "检查任务进度和已有产物，避免重复执行。"),
    "SKIPPED": ("本次工具调用被跳过", "检查前置步骤是否完成。"),
}


def tool(item, name, details):
    item["title"] = "工具调用"
    if name in TOOLS:
        item["tool"] = name
    if item["problem"]:
        result = details.get("result")
        code = result.get("code") if isinstance(result, dict) else None
        if isinstance(code, str) and code in TOOL_ERRORS:
            item["code"] = code
            item["reason"], item["advice"] = TOOL_ERRORS[code]
        else:
            item.update(reason="工具未返回可确认的成功结果", advice="查看任务的交互记录，核对工具权限、输入和执行环境。")


def task(item, kind, details):
    stage = kind.partition(".")[0]
    if stage == "step":
        item["title"] = "步骤验收通过" if kind == "step.passed" else "步骤验收未通过"
        return
    item["title"] = {"message": "消息处理", "verification": "任务验证", "watchdog": "运行状态检查",
                     "delivery": "通知投递", "batch": "批量模型请求"}.get(stage, "任务执行")
    if item["problem"]:
        if stage == "execution" and details.get("block_reason") == "evaluator_review_failed":
            item.update(code="evaluator_review_failed", reason="交付复核未通过",
                        advice="在对话中查看逐项验收结果，核对交付物、失败用例和验证环境。")
            changes = details.get("changed_files")
            if isinstance(changes, list) and changes and all(
                    isinstance(path, str) and path.rstrip('"').lower().endswith((".md", ".rst")) for path in changes):
                item.update(reason="交付复核未通过，本轮只有文档变更",
                            advice="如需可运行的程序，请核对需求范围与交付物，补齐实现、入口和运行文件后复验。")
        elif stage == "message":
            item.update(reason="消息处理未正常完成", advice="先查看消息回执和关联记录，确认任务是否已创建。")
        elif stage == "delivery":
            item.update(reason="通知未成功送达", advice="检查通知渠道及连接状态，先在对话中核对任务结果。")
        else:
            item.update(reason="本次处理未正常完成", advice="查看关联的模型和工具调用，在聊天页核对执行结果后再决定是否重试。")
