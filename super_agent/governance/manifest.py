"""Closed P4 proposal vocabulary and detached operator signatures."""
import base64
import hashlib
import json
import math
import re

from ..domain.errors import UserError
from ..domain.mandates import KNOWN_PERMISSIONS
from ..config import Config
from .boundary import BUDGET, PERMISSIONS

ROLES = {"proposer", "business", "risk", "operator"}
MAX_AGE = 1800


def require(condition, reason="P4 变更材料无效"):
    if not condition:
        raise UserError(reason)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value)


def checksum(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def unpack(encoded, size):
    require(isinstance(encoded, str) and len(encoded) <= 128)
    raw = base64.b64decode(encoded, validate=True)
    require(len(raw) == size and base64.b64encode(raw).decode() == encoded)
    return raw


def validate_policy(policy):
    require(isinstance(policy, dict) and set(policy) == {"environment", "nodes", "keys"})
    nodes, keys = policy["nodes"], policy["keys"]
    require(identifier(policy["environment"]) and isinstance(nodes, list) and 1 <= len(nodes) <= 128
            and all(identifier(n) for n in nodes) and nodes == sorted(set(nodes)))
    require(isinstance(keys, dict) and set(keys) == ROLES | {"observer:" + node for node in nodes})
    people, public = set(), set()
    for account in keys.values():
        require(isinstance(account, dict) and set(account) == {"id", "public"})
        name = account["id"]
        require(identifier(name) and name.casefold() not in {"rsi", "worker", "agent", "watchdog"})
        people.add(name.casefold())
        public.add(unpack(account["public"], 32))
    require(len(people) == len(public) == len(keys), "职责分离要求不同人员和独立签名密钥")


def validate_value(field, value):
    if field == "release":
        require(checksum(value), "发布目标必须是不可变工件摘要")
    elif field in PERMISSIONS:
        require(isinstance(value, list) and all(isinstance(p, str) and p in KNOWN_PERMISSIONS for p in value)
                and value == sorted(set(value)), "须登记排序后的有效权限清单")
        if field == "mandate_permissions":
            require("workspace.read" in value or value == ["simulation.execute"], "须明确登记实际权限上限")
        else:
            Config(**{field: value})
    elif field in BUDGET:
        if "_usd" in field:
            require(type(value) in (int, float) and 0 <= value <= 2**53 - 1 and math.isfinite(value))
        else:
            require(type(value) is int and (0 if field == "executor_task_tokens" else 1) <= value <= 2**53 - 1)
            Config(**{field: value})
    else:
        raise UserError("未登记的高风险资源")


def proposal(state, field, target, tests, ticket, created, expires, channel):
    require(field in state["values"] and identifier(ticket) and checksum(tests))
    require(type(created) is int and type(expires) is int and 0 < expires - created <= MAX_AGE)
    validate_value(field, target)
    require(channel == "external" or (channel == "local-limit" and field == "executor_task_tokens"
                                      and len(state["nodes"]) == 1), "本机执行仅支持单节点 Token 限额")
    old = state["values"][field]
    require(old != target, "目标值与当前值相同")
    impact = {"level": 4, "nodes": state["nodes"]}
    if field in PERMISSIONS:
        impact.update(added=sorted(set(target) - set(old)), removed=sorted(set(old) - set(target)))
    if field in BUDGET:
        impact.update(delta=target - old)
        if field == "executor_task_tokens":
            impact.update(unlimited=target == 0)
    return dict(schema="p4-v1", authority=state["authority"], environment=state["environment"],
                policy=state["policy"], version=state["version"], baseline=digest(state["values"]),
                field=field, channel=channel, before=old, after=target, rollback=old, tests=tests, ticket=ticket,
                created=created, expires=expires, impact=impact)


def sign(private_key, role, action, plan, *, at, **evidence):
    """Use only on the individual operator's machine, after review of the whole plan."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    require(isinstance(private_key, Ed25519PrivateKey))
    message = dict(role=role, action=action, plan=plan, at=at, evidence=evidence)
    return dict(message, signature=base64.b64encode(private_key.sign(canonical(message).encode())).decode())


def authenticate(policy, envelope, now):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    require(isinstance(envelope, dict) and set(envelope) == {"role", "action", "plan", "at", "evidence", "signature"})
    message = envelope.copy()
    signature = unpack(message.pop("signature"), 64)
    role = message["role"]
    require(isinstance(role, str) and role in policy["keys"] and type(message["at"]) is int
            and 0 <= now - message["at"] <= 300,
            "签名已过期或身份未登记")
    key = Ed25519PublicKey.from_public_bytes(unpack(policy["keys"][role]["public"], 32))
    try:
        key.verify(signature, canonical(message).encode())
    except InvalidSignature:
        raise UserError("P4 签名校验失败") from None
    return role, message["action"], message["plan"], message["evidence"]
