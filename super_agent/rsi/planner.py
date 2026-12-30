"""RSI routes evidence to a proposal. The model has no write/approval/evaluation tools."""
import json
from collections import defaultdict

from .. import model_management as models
from ..adapters.models import HttpJsonModelGateway
from ..application import execution_book as book
from ..domain.errors import UserError
from ..infrastructure import capture
from .impact import TARGET, assess


def propose(rows, *, session=None):
    groups = defaultdict(list)
    for row in rows:
        groups[row["category"]].append(row)
    proposals = []
    for category, group in sorted(groups.items()):
        count = len({r["task_id"] for r in group})
        if category in ("control", "await_outcome"):
            continue
        facts = dict(category=category, independent_tasks=count,
                     signals=sorted({k for r in group for k in r["evidence"]["signals"]}))
        route = "investigate" if count >= 3 or category == "investigate_interruption" else "insufficient"
        result = dict(facts, route=route, evidence=[r["evidence"]["refs"] for r in group],
                      impact=assess(), automatic_rollout=False)
        if session and route == "investigate":
            if not session.ledger or not session.deadline or not session.task_id:
                raise UserError("复盘须绑定预算与截止时间")
            gateway = models.gateway(session.config, "rsi_planner", HttpJsonModelGateway, session=session)
            response = capture.invoke("rsi_planner", gateway.complete_text,
                                      "只做归因，返回 JSON。route 取 external、business、investigate、framework。"
                                      "给出 hypothesis、counterexample、paths、tests、rollback、level。"
                                      "不得授权或宣称已修复。", json.dumps(facts), max_tokens=1500,
                                      operation="plan_improvement")
            suggestion = json.loads(response)
            if (suggestion.get("route") not in ("external", "business", "investigate", "framework")
                    or not all(suggestion.get(k) for k in ("hypothesis", "counterexample", "tests", "rollback"))
                    or not isinstance(suggestion.get("paths"), list)):
                raise UserError("方案缺少复现、反例或测试信息")
            result.update(route=suggestion["route"], suggestion=suggestion,
                          impact=assess(suggestion["paths"], predicted=suggestion["level"]))
        proposals.append(result)
    return proposals


def batching(evidence, revision):
    """A registered experiment, not an inference about live traffic."""
    goal = "在隔离副本创建合批等待窗口 10 ms 的候选参数"
    document = {
        "goal": goal, "current": "模拟网关使用 25 ms 的基线，低峰消息仍需等待合批",
        "scope": "只创建 " + TARGET + "。不得修改其他文件、配置、测试或权限。",
        "delivery": "只交付一个 JSON 文件和步骤证据", "questions": [],
        "requirements": [{"id": "R", "text": goal, "criteria": [{
            "id": "C", "method": "test", "verify": "严格解析候选文件并检查完整键集合、类型和值",
            "expected": "唯一键 batching_wait_ms，整数 10"}]}],
        "cases": [{"id": "T", "criterion": "C", "preconditions": ["受信基线没有候选文件"],
                   "actions": ["严格解析 UTF-8 JSON，拒绝重复键并断言唯一整型参数"],
                   "expected": "仅含 batching_wait_ms 等于整数 10", "evidence": "独立单元测试输出和快照",
                   "profile": "python_unittest"}],
        "steps": [{"id": "S", "objective": goal, "requires": [], "artifacts": [TARGET], "case_ids": ["T"]}],
    }
    plan = book.normalize(document, revision, book.digest(evidence))
    book.validate_plan(plan)
    return {"plan": plan, "hypothesis": "缩短合批等待能降低稀疏消息 P95，突发调用数不增加",
            "counterexample": "若突发合批率下降则否决", "evidence": evidence,
            "impact": assess([TARGET], isolated=True), "potential": assess(keys=["batching_wait_ms"]),
            "allowed": [TARGET], "rollback": "销毁隔离副本，保留原配置"}
