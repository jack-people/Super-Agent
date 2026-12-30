"""P4 operator ledger. All keys, receipts and inventories are disposable fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from super_agent.domain.errors import UserError
from super_agent.governance.ledger import Ledger
from super_agent.governance.local_budget import apply_limit
from super_agent.governance.manifest import ROLES, digest, sign
from super_agent.infrastructure.process_lock import StateLock
from super_agent.rsi.impact import assess

INVENTORY = {"release": "a"*64, "executor_task_tokens": 1200, "worker_permissions": ["workspace.read"]}
NODES = ["east", "west"]


def identities():
    keys = {name: Ed25519PrivateKey.generate() for name in ROLES | {"observer:" + n for n in NODES}}
    accounts = {name: dict(id=name.replace(":", "-"), public=base64.b64encode(
        key.public_key().public_bytes_raw()).decode()) for name, key in keys.items()}
    return keys, dict(environment="lab", nodes=NODES, keys=accounts)


class OperatorCommands(unittest.TestCase):
    def test_cli_approval_reads_frozen_bundle_and_signs_offline(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from cryptography.hazmat.primitives import serialization
        from super_agent.governance.__main__ import main

        keys, policy = identities()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "frozen"
            bundle.write_bytes(os.urandom(128))
            tests = sha256(bundle.read_bytes()).hexdigest()
            key = root / "signer"
            password = uuid4().hex
            key.write_bytes(keys["business"].private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(password.encode())))

            def save(name, data):
                target = root / name
                target.write_text(json.dumps(data), encoding="utf-8")
                return str(target)

            common = ["governance", "--policy", save("policy", policy)]

            def command(*args):
                extra = [] if args[0] == "sign" else ["--sqlite", str(root / "operator.sqlite")]
                with patch("sys.argv", common + extra + list(args)), redirect_stdout(StringIO()) as out, \
                        redirect_stderr(StringIO()):
                    main()
                    return json.loads(out.getvalue())

            command("init", save("initial", INVENTORY))
            plan = command("draft", "release", save("target", "c"*64), "--tests", tests, "--ticket", "case-0")
            proposal = sign(keys["proposer"], "proposer", "propose", plan, at=plan["created"])
            command("submit", save("proposal", proposal))
            args = ("sign", "business", "approve", save("plan", plan), "--key", str(key), "--bundle", str(bundle))
            with patch("getpass.getpass", side_effect=[digest(plan)[:12], password]):
                approved = command(*args)
            command("submit", save("approval", approved))
            self.assertEqual(command("status")["changes"][digest(plan)]["approvals"], ["business"])
            self.assertNotIn(password, json.dumps(command("audit")))
            bundle.write_bytes(b"modified")
            with self.assertRaises(SystemExit), patch("getpass.getpass", side_effect=AssertionError):
                command(*args)


class Governance(unittest.TestCase):
    dsn = None

    def setUp(self):
        self.keys, self.policy = identities()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.backend = dict(path=self.root / "ledger.sqlite")
        if self.dsn:
            import psycopg
            from psycopg import sql
            from psycopg.conninfo import make_conninfo
            schema = "p4test_" + uuid4().hex
            with psycopg.connect(self.dsn) as conn:
                self.assertTrue(conn.info.dbname.endswith("_test"))
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            self.backend = dict(postgres=make_conninfo(self.dsn, options="-c search_path=" + schema))

            def cleanup():
                with psycopg.connect(self.dsn) as db:
                    db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

            self.addCleanup(cleanup)
        self.ledger = Ledger(self.policy, **self.backend)
        self.ledger.initialize(INVENTORY)
        self.plan = self.ledger.draft("executor_task_tokens", 0, "f"*64, "case-01")
        self.now = self.plan["created"]

    def envelope(self, role, action, plan=None, **facts):
        return sign(self.keys[role], role, action, plan or self.plan, at=self.now, **facts)

    def submit(self, role, action, plan=None, **facts):
        return self.ledger.submit(self.envelope(role, action, plan, **facts))

    def approve(self, plan=None):
        self.submit("proposer", "propose", plan)
        self.submit("business", "approve", plan)
        self.submit("risk", "approve", plan)
        self.now = self.ledger.view()["as_of"]

    def prepare(self, plan=None):
        self.approve(plan)
        for node in NODES:
            self.submit("observer:" + node, "baseline", plan, snapshot=digest(INVENTORY))

    def verify(self, operation, node, observed, result="ok", plan=None):
        self.now = self.ledger.view()["as_of"]
        return self.submit("observer:" + node, "verify", plan, operation=operation,
                           snapshot=digest(observed), result=result)

    def test_distinct_keys_people_and_roles_are_required(self):
        for field in ("id", "public"):
            policy = deepcopy(self.policy)
            policy["keys"]["risk"][field] = policy["keys"]["business"][field]
            with self.assertRaises(UserError):
                Ledger(policy, **self.backend)
        self.submit("proposer", "propose")
        for role in ("proposer", "operator", "observer:east"):
            with self.assertRaises(UserError):
                self.submit(role, "approve")
        self.submit("risk", "approve")
        with self.assertRaises(UserError):
            self.submit("risk", "approve")
        self.keys["business"] = self.keys["proposer"]
        with self.assertRaises(UserError):
            self.submit("business", "approve")
        with self.assertRaises(UserError):
            self.submit("operator", "claim")
        self.assertFalse(self.ledger.view()["active"])

    def test_tampered_manifest_cross_environment_and_unregistered_resource(self):
        self.submit("proposer", "propose")
        for key, other in (("tests", "1"*64), ("after", 2500), ("rollback", 0), ("environment", "other"),
                           ("version", 1), ("expires", 9999999999), ("impact", {})):
            proposal = dict(self.plan, **{key: other})
            with self.assertRaises(UserError):
                self.submit("business", "approve", proposal)
        changed = self.envelope("business", "approve")
        changed["action"] = "revoke"
        with self.assertRaises(UserError):
            self.ledger.submit(changed)
        with self.assertRaises(UserError):
            Ledger(dict(self.policy, environment="alternate"), **self.backend).view()
        for field, value in [("worker_permissions", ["admin"]), ("release", "latest"),
                             ("executor_task_tokens", True), ("rsi", 10)]:
            with self.assertRaises(UserError):
                self.ledger.draft(field, value, "2"*64, "case-02")
        self.assertEqual(len(self.ledger.view(audit=True)["events"]), 1)

    def test_missing_stale_and_conflicting_baseline(self):
        self.approve()
        with self.assertRaises(UserError):
            self.submit("operator", "claim")
        for node in NODES:
            self.submit("observer:" + node, "baseline", snapshot=digest(INVENTORY))
        with patch.object(self.ledger, "_time", return_value=self.now+301), self.assertRaises(UserError):
            self.ledger.submit(sign(self.keys["operator"], "operator", "claim", self.plan, at=self.now+301))
        drift = self.submit("observer:east", "baseline", snapshot="c"*64)
        self.assertEqual(drift["status"], "drifted")
        with self.assertRaises(UserError):
            self.submit("operator", "claim")

    def test_revoke_expiry_and_no_order_even_on_resubmission(self):
        self.prepare()
        with patch.object(self.ledger, "_time", return_value=self.plan["expires"]):
            self.assertEqual(self.ledger.view()["changes"][digest(self.plan)]["status"], "expired")
            with self.assertRaises(UserError):
                self.ledger.submit(sign(self.keys["operator"], "operator", "claim", self.plan, at=self.plan["expires"]))
        self.submit("risk", "revoke")
        with self.assertRaises(UserError):
            self.submit("operator", "claim")
        with self.assertRaises(UserError):
            self.submit("proposer", "propose")

    def test_concurrent_claims_one_winner_stale_revision_stays_blocked(self):
        other = self.ledger.draft("release", "2"*64, "f"*64, "case-02")
        self.now = other["created"]
        self.prepare()
        self.prepare(other)

        def claim(plan):
            try:
                return Ledger(self.policy, **self.backend).submit(self.envelope("operator", "claim", plan))
            except UserError:
                return None

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(claim, [self.plan, other, other, self.plan]))
        winner, = [r for r in results if r]
        self.assertEqual(winner["fence"], 1)
        plan = winner["plan"]
        target = dict(INVENTORY, **{plan["field"]: plan["after"]})
        for node in NODES:
            final = self.verify(winner["operation"], node, target, plan=plan)
        self.assertEqual(final["status"], "applied")
        self.assertIsNone(claim(other))
        self.assertIsNone(claim(self.plan))
        self.assertEqual(self.ledger.view()["values"], target)

    def test_partial_result_restart_revoke_and_fenced_compensation(self):
        self.prepare()
        order = self.submit("operator", "claim")
        op = order["operation"]
        self.ledger = Ledger(self.policy, **self.backend)
        self.assertEqual(self.ledger.view()["active"], digest(self.plan))
        with self.assertRaises(UserError):
            self.submit("operator", "claim")
        target = dict(INVENTORY, executor_task_tokens=0)
        self.assertEqual(self.verify(op, "east", target)["status"], "applying")
        self.assertEqual(self.ledger.view()["values"], INVENTORY)
        with self.assertRaises(UserError):
            self.ledger.draft("release", "1"*64, "b"*64, "other")
        self.assertEqual(self.verify(op, "west", INVENTORY, "unknown")["status"], "frozen")
        self.now = self.ledger.view()["as_of"]
        self.submit("observer:east", "stopped", operation=op)
        with self.assertRaises(UserError):
            self.submit("operator", "rollback", operation=op)
        self.submit("observer:west", "stopped", operation=op)
        recovery = self.submit("operator", "rollback", operation=op)
        self.assertEqual(recovery["fence"], 2)
        with self.assertRaises(UserError):
            self.verify(op, "west", target)
        for node in NODES:
            result = self.verify(recovery["operation"], node, INVENTORY)
        self.assertEqual(result["status"], "rolled_back")
        self.assertEqual(self.ledger.view()["values"], INVENTORY)
        with self.assertRaises(UserError):
            self.submit("operator", "rollback", operation=op)

    def test_permission_increase_late_revoke_stops_forward_progress(self):
        plan = self.ledger.draft("worker_permissions", ["checks.run", "workspace.read"], "b"*64, "case-03")
        self.now = plan["created"]
        self.assertEqual(plan["impact"]["added"], ["checks.run"])
        self.prepare(plan)
        order = self.submit("operator", "claim", plan)
        self.assertEqual(self.submit("business", "revoke", plan)["status"], "frozen")
        with self.assertRaises(UserError):
            self.verify(order["operation"], "east", INVENTORY, plan=plan)

    def test_audit_failure_aborts_claim_and_modified_history_is_detected(self):
        self.prepare()
        transaction = self.ledger._transaction

        @contextmanager
        def crash():
            with transaction() as db:
                yield db
                raise OSError("simulated crash before commit")

        with patch.object(self.ledger, "_transaction", crash), self.assertRaises(OSError):
            self.submit("operator", "claim")
        self.assertIsNone(self.ledger.view()["active"])
        self.assertEqual(len(self.ledger.view(audit=True)["events"]), 5)
        with self.ledger._transaction() as db:
            row = db.execute("SELECT entry FROM p4_events WHERE position=2").fetchone()
            item = json.loads(row["entry"])
            item["envelope"]["plan"]["after"] = 42
            db.execute("UPDATE p4_events SET entry=? WHERE position=2", (json.dumps(item),))
        with self.assertRaises(UserError):
            self.ledger.view()

    def test_local_budget_operator_only_and_separate_readback(self):
        """Use an isolated ledger and state directory. Inject the file/SQL split on PostgreSQL."""
        policy = deepcopy(self.policy)
        policy["nodes"] = ["east"]
        del policy["keys"]["observer:west"]
        if self.dsn:
            import psycopg
            from super_agent.config import Config
            from super_agent.infrastructure.postgres_budget import policy as budget_policy, PostgresLedger
            from super_agent.infrastructure.budget_schema import VERSION
            dsn = self.backend["postgres"]
            db_id = str(uuid4())
            with psycopg.connect(dsn) as db:
                db.execute("CREATE TABLE budget_ledgers (ledger_id TEXT PRIMARY KEY, schema_version INTEGER, "
                           "state TEXT, policy TEXT, verified_at TIMESTAMPTZ)")
        else:
            db_id = ""
        authority = Ledger(policy, path=self.root / "budget-control.sqlite")
        self.ledger = authority
        uid = authority.initialize(INVENTORY)
        self.plan = authority.draft("executor_task_tokens", 600, "c"*64, "case-04", channel="local-limit")
        self.now = self.plan["created"]
        self.approve()
        self.submit("observer:east", "baseline", snapshot=digest(INVENTORY))
        envelope = self.envelope("operator", "claim")
        root = self.root.resolve()
        config = root / "config.local.json"
        settings = dict(executor_task_tokens=1200, consumer_jobs=["rsi"], postgres_budget_ledger_id=db_id)
        config.write_text(json.dumps(settings), encoding="utf-8")
        pin = dict(authority=uid, policy=digest(policy), node="east", directory=str(root),
                   ledger=str(authority.path), config=str(config), config_sha256=sha256(config.read_bytes()).hexdigest())
        with self.assertRaises(UserError):
            apply_limit(authority, envelope, root)
        (root / "p4-binding.json").write_text(json.dumps(pin), encoding="utf-8")
        with self.assertRaises(UserError):
            authority.submit(envelope)
        lock = StateLock(root)
        try:
            with self.assertRaises(UserError):
                apply_limit(authority, envelope, root)
        finally:
            lock.close()
        limit = root / "task-token-limit"
        limit.write_text("1300", encoding="ascii")
        with self.assertRaises(UserError):
            apply_limit(authority, envelope, root)
        limit.write_text("1200", encoding="ascii")
        if self.dsn:
            cfg = Config(**settings)
            with self.assertRaises(UserError):
                PostgresLedger(None, cfg, root).set_limit(600)
            with psycopg.connect(dsn) as db:
                db.execute("INSERT INTO budget_ledgers VALUES(%s,%s,'active',%s,now())",
                           (db_id, VERSION, budget_policy(cfg, 1200)))
            env = patch("super_agent.governance.local_budget.os")
            env.start().environ = {"SUPER_AGENT_DATABASE_URL": dsn}
            self.addCleanup(env.stop)
        result = apply_limit(authority, envelope, root)
        self.assertEqual(result["local_readback"], 600)
        self.assertEqual(authority.view()["values"], INVENTORY)
        with self.assertRaises(UserError):
            apply_limit(authority, envelope, root)
        if self.dsn:
            with psycopg.connect(dsn) as db:
                self.assertEqual(db.execute("SELECT policy FROM budget_ledgers").fetchone()[0], budget_policy(cfg, 600))
                db.execute("UPDATE budget_ledgers SET policy=%s", (budget_policy(cfg, 1200),))
        op = result["operation"]
        self.assertEqual(self.verify(op, "east", INVENTORY)["status"], "frozen")
        self.now = authority.view()["as_of"]
        self.submit("observer:east", "stopped", operation=op)
        rollback = apply_limit(authority, self.envelope("operator", "rollback", operation=op), root)
        self.assertEqual(limit.read_text("ascii"), "1200")
        self.assertEqual(self.verify(rollback["operation"], "east", INVENTORY)["status"], "rolled_back")
        if self.dsn:
            with psycopg.connect(dsn) as db:
                self.assertEqual(db.execute("SELECT policy FROM budget_ledgers").fetchone()[0], budget_policy(cfg, 1200))

    def test_frozen_rollback_failure_needs_new_readback_never_another_mutation(self):
        self.prepare()
        op = self.submit("operator", "claim")["operation"]
        self.verify(op, "east", INVENTORY, "failed")
        self.now = self.ledger.view()["as_of"]
        for node in NODES:
            self.submit("observer:" + node, "stopped", operation=op)
        rollback = self.submit("operator", "rollback", operation=op)["operation"]
        self.verify(rollback, "east", INVENTORY)
        self.assertEqual(self.verify(rollback, "west", INVENTORY, "failed")["status"], "reconciling")
        with self.assertRaises(UserError):
            self.submit("operator", "rollback", operation=rollback)
        with patch.object(self.ledger, "_time", return_value=self.now+30):
            self.assertEqual(self.verify(rollback, "west", INVENTORY)["status"], "reconciling")
            self.assertEqual(self.verify(rollback, "east", INVENTORY)["status"], "rolled_back")

    def test_governance_cannot_be_changed_by_rsi(self):
        for change in [dict(paths=["super_agent/governance/ledger.py"]), dict(keys=["executor_task_tokens"]),
                       dict(keys=["executor_daily_usd"]), dict(keys=["worker_permissions"])]:
            verdict = assess(**change)
            self.assertEqual((verdict["level"], verdict["action"]), (4, "deny"))
        with self.assertRaises(UserError):
            self.ledger.draft("release", "b"*64, "b"*64, "case-05", channel="local-limit")
        with self.assertRaises(UserError):
            self.ledger.draft("verifier_permissions", ["commands.run", "workspace.read"], "1"*64, "case-06")


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_P4_DSN"), "requires a dedicated P4 PostgreSQL test database")
class PostgresGovernance(Governance):
    dsn = os.getenv("SUPER_AGENT_TEST_P4_DSN")
