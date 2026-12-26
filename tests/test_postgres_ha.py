"""Policy tests also run on installations without the optional database driver."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent import postgres_ha
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure.postgres_ha import evaluate, inspect_primary
from super_agent.infrastructure.store_factory import create_store


class Protection(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(postgres_ha_system_id="1234", postgres_ha_standby="sa_peer",
                          postgres_budget_ledger_id=str(uuid4()), postgres_ha_max_lag_bytes=64)
        self.row = dict(system_id="1234", replica=False, ledger_ok=True, fsync="on", durability="remote_apply",
                        names="FIRST 1 (sa_peer)", senders=1, synced=True, flush_bytes=0, replay_bytes=64)

    def test_explicit_opt_in_and_no_sqlite_fallback(self):
        self.assertIsNone(inspect_primary(None, Config()))
        for item in (dict(postgres_ha_system_id=""), dict(postgres_ha_system_id=123),
                     dict(postgres_ha_standby=""), dict(postgres_ha_standby="*"),
                     dict(postgres_ha_max_lag_bytes=-1), dict(postgres_ha_max_lag_bytes=True),
                     dict(postgres_budget_ledger_id="")):
            with self.subTest(item), self.assertRaises(UserError):
                replace(self.cfg, **item)
        with TemporaryDirectory() as folder, self.assertRaises(UserError):
            create_store(Path(folder), config=self.cfg)

    def test_identity_rejection_also_protects_reads(self):
        for field in (dict(system_id="321"), dict(replica=True), dict(ledger_ok=False)):
            with self.assertRaises(DatabaseUnavailable):
                evaluate(dict(self.row, **field), self.cfg)

    def test_require_one_named_physical_sender_and_remote_apply(self):
        for names in ("sa_peer", "FIRST 1 (sa_peer)", "first 1(sa_peer)"):
            self.assertTrue(evaluate(dict(self.row, names=names), self.cfg)["protected"])
        for item in (dict(fsync="off"), dict(durability="on"), dict(durability="local"),
                     dict(names="*"), dict(names=""), dict(names="sa_peer,other"), dict(names="any 1 (other)"),
                     dict(senders=0), dict(senders=2), dict(synced=False), dict(synced=None),
                     dict(flush_bytes=None), dict(replay_bytes=None)):
            with self.subTest(item):
                self.assertFalse(evaluate(dict(self.row, **item), self.cfg)["protected"])

    def test_lag_limit_and_redacted_metrics(self):
        state = evaluate(dict(self.row, replay_bytes=65, flush_bytes=-2), self.cfg)
        self.assertEqual(state, dict(reason="replication_lag", protected=False, replay_bytes=65, flush_bytes=0))

    def test_diagnostics_never_print_configuration_or_driver_exception(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "ha.json"
            path.write_text("{}", encoding="utf-8")
            out = StringIO()
            with patch.object(postgres_ha, "probe", side_effect=RuntimeError("sensitive")), redirect_stdout(out):
                self.assertEqual(postgres_ha.main(["primary", "--config", str(path)]), 1)
            self.assertEqual(json.loads(out.getvalue()), {"ok": False, "reason": "check_unavailable"})

    def test_candidate_requires_both_timeline_and_wal_boundary(self):
        for timeline, point in ((1, None), (0, "0/1"), (1, "bad"), (1, "0/0"), (2, "0/1;")):
            with self.assertRaises(ValueError):
                postgres_ha.candidate(None, self.cfg, timeline, point)
