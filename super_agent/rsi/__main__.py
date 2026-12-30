"""Local operator CLI. It never loads a running service's settings or issues a rollout."""
import argparse
import getpass
import json
from pathlib import Path

from ..application import execution_book as book
from ..domain.errors import UserError
from . import lab, policy, trials


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "execute", "status", "revoke", "retain", "recommend"))
    parser.add_argument("--lab", type=Path, required=True)
    args = parser.parse_args()
    root = args.lab.resolve()
    actor = getpass.getuser()
    marker = root / "rsi-revision"
    if args.action == "prepare":
        root.mkdir(parents=True, exist_ok=False)
    elif not marker.is_file():
        parser.error("请指定已初始化的独立实验目录")
    with lab.laboratory(root, actor) as app:
        cfg = app.engine.config
        if args.action == "prepare":
            manifest = lab.discover(app, actor)
            marker.write_text(manifest["revision"], encoding="ascii")
        rid = marker.read_text(encoding="ascii")
        with app.store.tx(write=False) as db:
            row, manifest, bundle = policy.load(db, rid)
            policy.require(row["actor"] == actor, "操作员不一致")
            previous = db.execute("SELECT report FROM rsi_decisions WHERE revision=?", (rid,)).fetchone()
        if args.action in ("prepare", "status", "execute"):
            print(book.render(manifest["plan"]))
            print(json.dumps(dict(revision=rid, state=row["state"], manifest=row["digest"],
                                  bundle=row["bundle"], baseline=manifest["commit"], scope=manifest["allowed"],
                                  level=manifest["impact"]["level"],
                                  protocol={k: v for k, v in bundle["protocol"].items() if k != "seed"},
                                  previous=json.loads(previous["report"]) if previous else None), ensure_ascii=False))
        if args.action == "execute":
            reply = input("请人工输入当前执行书的确认指令，仅允许隔离写入，30 分钟内有效。\n").strip()
            policy.approve(app.store, cfg, actor, rid, row["digest"], reply)
            tid, work = lab.execute(app, rid)
            print(json.dumps(trials.run(app.store, cfg, rid, tid, work), ensure_ascii=False))
        elif args.action == "revoke":
            policy.stop(app.store, actor, rid)
        elif args.action in ("retain", "recommend"):
            lab.decide(app, rid, actor, args.action)
            print("人工裁决已归档，未发布。")


if __name__ == "__main__":
    try:
        main()
    except (UserError, FileExistsError) as exc:
        raise SystemExit(str(exc)) from exc
