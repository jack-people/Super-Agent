"""Frozen verifier assets for the first data-only intervention."""
import hashlib
import json
from pathlib import Path
import platform
import sys

from ..application import execution_book as book
from ..domain.errors import UserError
from ..runtime.step_verifier import _importable_case
from ..runtime.delivery_review import _PROBE_ARGV
from .impact import TARGET

BASE = {"baseline.json": b'{"batching_wait_ms":25}\n'}
IMAGE = "rsi-data-only:1"
PROBE = f'''import unittest, json
from pathlib import Path

class Candidate(unittest.TestCase):
    def test_window(self):
        pairs = json.loads(Path("{TARGET}").read_text(encoding="utf-8"),
                           object_pairs_hook=lambda rows: tuple(rows))
        self.assertEqual(pairs, (("batching_wait_ms", 10),))
        self.assertIs(type(pairs[0][1]), int)
'''


def window(raw):
    """Independent parser outside the candidate sandbox, including duplicate detection."""
    if not isinstance(raw, bytes) or len(raw) > 256:
        raise UserError("参数大小不合法")

    def unique(pairs):
        if len(pairs) != 1:
            raise UserError("参数必须只有一个键")
        return dict(pairs)

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise UserError("无效候选 JSON") from exc
    if type(value) is not dict or type(value.get("batching_wait_ms")) is not int or value["batching_wait_ms"] != 10:
        raise UserError("窗口必须是整数 10")
    return value["batching_wait_ms"]


def environment():
    root = Path(__file__).resolve().parents[1]
    paths = ("rsi/bundles.py", "rsi/trials.py", "rsi/impact.py", "rsi/policy.py",
             "evaluation/batching_experiment.py", "evaluation/baseline.py", "application/evaluation.py",
             "application/batch_collector.py", "application/batching.py", "runtime/step_verifier.py",
             "runtime/delivery_review.py", "application/execution_book.py", "rsi/sandbox.py",
             "rsi/verification.py", "rsi/planner.py", "rsi/observations.py", "application/rsi_dispatch.py")
    return {"python": sys.version, "os": platform.platform(), "image": IMAGE,
            "runner": {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in paths}}


def freeze(plan, nonce):
    book.validate_plan(plan)
    if len(plan["cases"]) != 1 or plan["cases"][0]["profile"] != "python_unittest" or plan["questions"]:
        raise UserError("本试点仅支持已确认范围内的单用例")
    code = _importable_case(PROBE)
    compile(code, "<frozen>", "exec")
    return {"version": 1, "nonce": nonce, "book": plan["version"], "scripts": {"case:TC01": code},
            "script_hash": book.digest(code), "argv": _PROBE_ARGV, "environment": environment(),
            "independent": ["strict-type", "unique-key", "scope", "routing-regression"],
            "protocol": {"A": 25, "B": 10, "concurrency": 2, "max_batch": 4, "repeats": 3,
                         "topics": {"development": 60, "validation": 20, "sealed": 20},
                         "min_gain": 0.1, "max_extra_calls": 0, "bootstrap": 1000,
                         "seed": int(book.digest(nonce)[:8], 16), "candidates": 1,
                         "trial_retries": 0, "paid_replay_calls": 0}}


def verify(bundle, plan):
    if bundle != freeze(plan, bundle["nonce"]):
        raise UserError("测试包、评分器或环境已改变，须重新冻结")
