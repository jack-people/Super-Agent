"""Model selection only. Operation IDs remain independent permission and accounting boundaries."""
from .domain.errors import UserError


# Stable operation key -> UI label, model group, journal operation.
OPERATIONS = {
    "executor": ("任务执行", "worker", "execute_task"),
    "planner": ("需求分析与规划", "planner", "analyze_requirements"),
    "rsi_planner": ("自我改进方案", "planner", "plan_improvement"),
    "experiment_evaluator": ("独立实验评估", "verifier", "evaluate_experiment"),
    "router": ("意图路由与直接答复", "router", "route_intent"),
    "tool_planner": ("路由工具规划", "router", "plan_router_tool"),
    "context_review": ("执行上下文整理", "worker", "compact_context"),
    "step_verifier": ("步骤验证", "verifier", "verify_step"),
    "test_generator": ("生成验收用例", "verifier", "generate_test_case"),
    "verifier": ("交付验收", "verifier", "review_delivery"),
    "summary": ("对话摘要", "router", "summarize_thread"),
    "memory": ("后台记忆提取", "memory", "extract_memory"),
    "watchdog": ("运行状态检查", "watchdog", "diagnose_progress"),
}
LABELS = {key: value[0] for key, value in OPERATIONS.items()}
OWNERS = {key: value[1] for key, value in OPERATIONS.items()}
CORE = {"router": "router", "worker": "executor", "verifier": "verifier", "memory": "memory"}
SPECIAL = {"planner": "worker", "watchdog": "router"}
DEFAULT = {"provider": "deepseek", "deepseek": "", "codex": ""}
INHERIT = dict(DEFAULT, provider="inherit")


def new_groups():
    return {"core": {key: DEFAULT.copy() for key in CORE},
            "special": {key: INHERIT.copy() for key in SPECIAL}, "overrides": {}}


def expand(groups, independent_planner):
    """Fixed, acyclic inheritance. Overrides never propagate to sibling operations."""
    sources = groups["core"].copy()
    for name, parent in SPECIAL.items():
        spec = groups["special"][name]
        if spec["provider"] == "inherit":
            spec = DEFAULT if name == "planner" and independent_planner else sources[parent]
        sources[name] = spec
    roles = {key: sources[group] for key, group in OWNERS.items()}
    # Only the execution site knows the actual task selection and pinned profile version.
    roles["context_review"] = INHERIT
    roles.update(groups["overrides"])
    return {key: spec.copy() for key, spec in roles.items()}


def import_flat(roles, independent_planner):
    """V1 omitted keys meant system defaults, even when the parent was explicitly changed."""
    groups = new_groups()
    for group, key in CORE.items():
        groups["core"][group] = roles.get(key, DEFAULT).copy()
    inherited = expand(groups, independent_planner)
    for key in SPECIAL:
        if key in roles or inherited[key] != DEFAULT:
            groups["special"][key] = roles.get(key, DEFAULT).copy()
    for key in LABELS.keys() - CORE.values() - SPECIAL.keys():
        if key in ("rsi_planner", "experiment_evaluator") and key not in roles:
            continue
        fallback = INHERIT if key == "context_review" else DEFAULT
        spec = roles.get(key, fallback)
        if spec != INHERIT and (key in roles or spec != inherited[key]):
            groups["overrides"][key] = spec.copy()
    return groups


def check_shape(groups):
    if not isinstance(groups, dict) or groups.keys() != {"core", "special", "overrides"} or not all(
            isinstance(value, dict) for value in groups.values()):
        raise UserError("请提供核心角色、特殊角色与环节覆盖。")
    if (groups["core"].keys() != CORE.keys() or groups["special"].keys() != SPECIAL.keys()
            or groups["overrides"].keys() - LABELS.keys()):
        raise UserError("模型配置包含未知角色或缺少必要角色。")
