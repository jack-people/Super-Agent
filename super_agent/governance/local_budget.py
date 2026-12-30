"""Explicit offline operator command. Never imported by the service or by RSI."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path

from ..config import Config
from ..infrastructure.process_lock import StateLock
from ..runtime.worker_budget import save_task_token_limit, task_token_limit
from .manifest import digest, require


def _binding(ledger, state, directory):
    # Provisioned separately by an administrator. Neither HTTP nor a proposal supplies these paths.
    pin = directory / "p4-binding.json"
    require(not pin.is_symlink() and pin.is_file(), "缺少本机运维绑定")
    binding = json.loads(pin.read_text("utf-8-sig"))
    require(binding["authority"] == state["authority"] and binding["policy"] == digest(ledger.policy)
            and binding["node"] == state["nodes"][0] and len(state["nodes"]) == 1
            and binding["ledger"] == (str(ledger.path) if ledger.path else "postgres")
            and binding["directory"] == str(directory), "治理库或节点身份不匹配")
    config = Path(binding["config"])
    require(config.is_absolute() and config.is_file() and not config.is_symlink())
    raw = config.read_bytes()
    require(sha256(raw).hexdigest() == binding["config_sha256"], "启动配置已变化，需重新核对运维绑定")
    cfg = Config(**json.loads(raw.decode("utf-8-sig")))
    require(cfg.runtime_role == "all" and not cfg.cross_node_enabled, "分布式部署须走外部变更流程")
    return cfg


@contextmanager
def _budget_policy(cfg, allowed, target):
    """Serialize with existing reservations. A split file/SQL change can only be compensated."""
    if not cfg.postgres_budget_ledger_id:
        yield
        return
    import psycopg
    from ..infrastructure.postgres_budget import VERSION, policy

    with psycopg.connect(os.environ["SUPER_AGENT_DATABASE_URL"], connect_timeout=5) as db:
        db.execute("SET LOCAL lock_timeout='10s'")
        row = db.execute("SELECT policy FROM budget_ledgers WHERE ledger_id=%s AND schema_version=%s "
                         "AND state='active' AND verified_at IS NOT NULL FOR UPDATE",
                         (cfg.postgres_budget_ledger_id, VERSION)).fetchone()
        require(row and row[0] in {policy(cfg, n) for n in allowed}, "额度账本基线不符")
        yield
        new = policy(cfg, target)
        changed = db.execute("UPDATE budget_ledgers SET policy=%s WHERE ledger_id=%s AND policy=%s RETURNING policy",
                             (new, cfg.postgres_budget_ledger_id, row[0])).fetchone()
        require(changed and changed[0] == new, "额度账本核验失败")


def apply_limit(ledger, envelope, directory):
    """Consume before effect. A lost acknowledgement always leaves a durable, blocking operation."""
    directory = Path(directory).resolve(strict=True)
    envelope = json.loads(json.dumps(envelope, allow_nan=False))
    plan = envelope["plan"]
    require(plan["channel"] == "local-limit" and plan["field"] == "executor_task_tokens"
            and envelope["action"] in ("claim", "rollback") and envelope["role"] == "operator")
    rollback = envelope["action"] == "rollback"
    allowed = {plan["before"], plan["after"]} if rollback else {plan["before"]}
    target = plan["rollback"] if rollback else plan["after"]
    with closing(StateLock(directory)):
        cfg = _binding(ledger, ledger.view(), directory)
        require(not (directory / "task-token-limit").is_symlink())
        require(task_token_limit(directory, cfg.executor_task_tokens) in allowed, "实际额度不符合预期版本")
        order = ledger.submit(envelope, local_limit=True)
        # Serialize revocation with the effect, independently of the already committed consumption.
        with ledger._transaction() as db:
            state, _, _, now = ledger._load(db)
            change = state["changes"][order["change"]]
            require(state["active"] == order["change"] and change["operation"] == order["operation"]
                    and change["status"] == ("rolling_back" if rollback else "applying")
                    and (rollback or now < plan["expires"]), "授权已失效，请核对原操作")
            require(_binding(ledger, state, directory) == cfg)
            with _budget_policy(cfg, allowed, target):
                require(task_token_limit(directory, cfg.executor_task_tokens) in allowed)
                save_task_token_limit(directory, target)
                require(task_token_limit(directory, cfg.executor_task_tokens) == target, "额度读回不一致")
    # The operator's readback cannot substitute for the independent observer's signed verification.
    return dict(order, local_readback=target, requires_independent_verification=True)
