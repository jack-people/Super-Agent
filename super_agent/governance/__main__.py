"""Offline P4 operator tool. This command never starts the application or runs a deployment."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .ledger import Ledger
from .manifest import canonical, digest, require, sign, unpack, validate_policy, validate_value


def _unique(items):
    result = {}
    for name, value in items:
        require(name not in result, "重复字段")
        result[name] = value
    return result


def read(path):
    require(path.is_file() and path.stat().st_size <= 65536)
    return json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique)


def _sign(args, policy):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    role, action, plan = args.role, args.action, read(args.plan)
    require(role in policy["keys"] and plan["policy"] == digest(policy))
    if action == "approve":
        require(args.bundle and hashlib.sha256(args.bundle.read_bytes()).hexdigest() == plan["tests"],
                "须在审批机核对原冻结测试包")
    evidence = {}
    if action in ("verify", "stopped", "rollback"):
        require(args.operation is not None)
        evidence["operation"] = args.operation
    if action in ("baseline", "verify"):
        if action == "verify":
            require(args.result is not None)
            evidence["result"] = args.result
        values = read(args.snapshot) if args.snapshot else None
        if values is not None:
            for key, value in values.items():
                validate_value(key, value)
        require(values or (action == "verify" and args.result == "unknown"))
        evidence["snapshot"] = digest(values)
    print(json.dumps(dict(action=action, role=role, plan=plan, evidence=evidence), ensure_ascii=False, indent=2),
          file=sys.stderr)
    tag = digest(plan)[:12]
    require(getpass.getpass(f"核对全部内容后输入摘要前缀 {tag} 确认签名：") == tag)
    key = serialization.load_pem_private_key(
        args.key.read_bytes(), password=getpass.getpass("个人签名密钥口令：").encode())
    require(isinstance(key, Ed25519PrivateKey) and
            key.public_key().public_bytes_raw() == unpack(policy["keys"][role]["public"], 32))
    return sign(key, role, action, plan, at=int(time.time()), **evidence)


def run(args):
    policy = read(args.policy)
    validate_policy(policy)
    if args.command == "sign":
        return _sign(args, policy)
    ledger = Ledger(policy, path=args.sqlite, postgres=os.environ["SUPER_AGENT_P4_DSN"] if args.postgres else None)
    if args.command == "init":
        return dict(authority=ledger.initialize(read(args.inventory)))
    if args.command == "draft":
        return ledger.draft(args.field, read(args.target), args.tests, args.ticket, args.ttl, channel=args.channel)
    if args.command == "apply-limit":
        from .local_budget import apply_limit
        return apply_limit(ledger, read(args.envelope), args.state_dir)
    if args.command == "submit":
        return ledger.submit(read(args.envelope))
    return ledger.view(audit=args.command == "audit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--sqlite", type=Path)
    backend.add_argument("--postgres", action="store_true", help="dedicated operator DB from SUPER_AGENT_P4_DSN")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("inventory", type=Path)
    commands.add_parser("status")
    commands.add_parser("audit")
    commands.add_parser("submit").add_argument("envelope", type=Path)
    apply = commands.add_parser("apply-limit")
    apply.add_argument("envelope", type=Path)
    apply.add_argument("--state-dir", type=Path, required=True)
    draft = commands.add_parser("draft")
    draft.add_argument("field")
    draft.add_argument("target", type=Path, help="JSON file containing only the proposed field value")
    draft.add_argument("--tests", required=True, help="SHA-256 of the frozen test bundle")
    draft.add_argument("--ticket", required=True)
    draft.add_argument("--channel", choices=("external", "local-limit"), default="external")
    draft.add_argument("--ttl", type=int, default=1800)
    offline = commands.add_parser("sign")
    offline.add_argument("role")
    offline.add_argument("action", choices=("propose", "approve", "revoke", "baseline", "claim",
                                            "verify", "stopped", "rollback"))
    offline.add_argument("plan", type=Path)
    offline.add_argument("--key", type=Path, required=True, help="encrypted individual Ed25519 PEM file")
    offline.add_argument("--bundle", type=Path, help="original frozen test bundle, required for approval")
    offline.add_argument("--operation")
    offline.add_argument("--snapshot", type=Path, help="observed inventory on this node")
    offline.add_argument("--result", choices=("ok", "unknown", "failed"))
    args = parser.parse_args()
    try:
        result = run(args)
        print(canonical(result))
    except Exception as exc:
        # Do not echo driver errors, private filenames, submitted material or credentials.
        from ..domain.errors import UserError
        parser.exit(1, (str(exc) if isinstance(exc, UserError) else "P4 操作失败，请检查输入、密钥和治理库") + "\n")


if __name__ == "__main__":
    main()
