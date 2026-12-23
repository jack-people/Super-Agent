"""P2 A12: repeat the fixed 50-round script across context configurations.

Runs the real direct-model executor in isolated subprocesses, keeps one raw
sample per run under out/p2/metrics/raw/, and prints medians. No real service,
model or production state is touched.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tests" / "p2_long_task_worker.py"
RAW = ROOT / "out" / "p2" / "metrics" / "raw"

VARIANTS = {
    "baseline": {"management": 0, "log": 0, "shadow": 0, "restore": 0},
    "log": {"management": 1, "log": 1, "shadow": 0, "restore": 0},
    "shadow": {"management": 1, "log": 1, "shadow": 1, "restore": 0},
    "restore": {"management": 1, "log": 1, "shadow": 1, "restore": 1},
}

FIELDS = (
    "main_requests", "review_calls", "compress_calls", "compressed_turns",
    "main_prompt_tokens", "main_completion_tokens", "review_tokens",
    "request_bytes_total", "request_bytes_peak", "peak_final_request_tokens",
    "peak_estimated_input_tokens", "assembly_ms_total", "session_entries",
    "session_payload_bytes", "artifacts", "artifact_bytes", "steps",
)


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONUTF8"] = "1"
    for name in list(result):
        if "proxy" in name.lower():
            result.pop(name, None)
    return result


def command(root: Path, mode: str, flags: dict) -> list[str]:
    return [
        sys.executable, "-B", str(WORKER), "--root", str(root), "--mode", mode,
        "--breakpoint", "long_round_35", "--restore", str(flags["restore"]),
        "--management", str(flags["management"]), "--log", str(flags["log"]),
        "--shadow", str(flags["shadow"]),
    ]


def run_mode(root: Path, mode: str, flags: dict, timeout: float = 240.0) -> dict:
    proc = subprocess.run(command(root, mode, flags), cwd=str(ROOT), env=env(),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"{mode} failed: {proc.stderr[-2000:]}\n{proc.stdout[-800:]}")
    return json.loads((root / "report.json").read_text(encoding="utf-8"))


def crash_at_round_35(root: Path, flags: dict) -> dict:
    ready = root / "ready.json"
    proc = subprocess.Popen(command(root, "crash", flags), cwd=str(ROOT), env=env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    try:
        waited = 0.0
        while not ready.exists() and proc.poll() is None and waited < 120:
            time.sleep(0.1)
            waited += 0.1
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise RuntimeError(f"crash exited early: {err[-2000:]}\n{out[-800:]}")
        if not ready.exists():
            raise RuntimeError("round-35 ready signal missing")
        info = json.loads(ready.read_text(encoding="utf-8"))
        proc.kill()
        proc.wait(timeout=15)
        return info
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)


def collect(variant: str, flags: dict, sample: int) -> dict:
    root = RAW / f"{variant}-{sample}-{time.time_ns()}"
    root.mkdir(parents=True, exist_ok=True)
    pre_restore = None
    if flags["restore"]:
        pre_restore = crash_at_round_35(root, flags)
        report = run_mode(root, "restart", flags)
    else:
        report = run_mode(root, "control", flags)
    (root / "sample.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    sample_data = {"variant": variant, "sample": sample, "status": report.get("task_status")}
    for field in FIELDS:
        sample_data[field] = report.get(field)
    sample_data["budget_tokens"] = (report.get("budget") or {}).get("task_tokens")
    sample_data["shadow"] = report.get("shadow")
    sample_data["restore"] = report.get("restore")
    sample_data["cost_scope"] = report.get("cost_scope")
    # Cost phases: the restore report covers only the post-restore rounds (35-50).
    # Keep the pre-restore checkpoint counters so the full 50-round cost can be
    # reconstructed by summation without treating 16 rounds as the whole task.
    sample_data["cost_phases"] = {
        "post_restore": {
            "main_requests": report.get("main_requests"),
            "review_calls": report.get("review_calls"),
            "review_tokens": report.get("review_tokens"),
            "request_bytes_total": report.get("request_bytes_total"),
        },
        "pre_restore": ({
            "main_requests": pre_restore.get("main_requests"),
            "review_calls": pre_restore.get("review_calls"),
            "review_tokens": pre_restore.get("review_tokens"),
            "main_prompt_tokens": pre_restore.get("main_prompt_tokens"),
            "main_completion_tokens": pre_restore.get("main_completion_tokens"),
            "request_bytes_total": pre_restore.get("request_bytes_total"),
        } if pre_restore is not None else None),
        "full_task": (
            {
                "main_requests": (pre_restore.get("main_requests") or 0)
                + (report.get("main_requests") or 0),
                "review_calls": (pre_restore.get("review_calls") or 0)
                + (report.get("review_calls") or 0),
                "review_tokens": (pre_restore.get("review_tokens") or 0)
                + (report.get("review_tokens") or 0),
                "main_prompt_tokens": (pre_restore.get("main_prompt_tokens") or 0)
                + (report.get("main_prompt_tokens") or 0),
                "main_completion_tokens": (pre_restore.get("main_completion_tokens") or 0)
                + (report.get("main_completion_tokens") or 0),
                "request_bytes_total": (pre_restore.get("request_bytes_total") or 0)
                + (report.get("request_bytes_total") or 0),
            } if pre_restore is not None else {
                "main_requests": report.get("main_requests"),
                "review_calls": report.get("review_calls"),
                "review_tokens": report.get("review_tokens"),
                "main_prompt_tokens": report.get("main_prompt_tokens"),
                "main_completion_tokens": report.get("main_completion_tokens"),
                "request_bytes_total": report.get("request_bytes_total"),
            }),
    }
    return sample_data


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--variants", default=",".join(VARIANTS))
    args = parser.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    samples: dict[str, list[dict]] = {}
    for variant in args.variants.split(","):
        flags = VARIANTS[variant]
        samples[variant] = []
        for index in range(1, args.repeats + 1):
            item = collect(variant, flags, index)
            samples[variant].append(item)
            print(f"{variant} #{index}: status={item['status']} "
                  f"requests={item['main_requests']} peak={item['peak_final_request_tokens']} "
                  f"tokens={item['budget_tokens']}", flush=True)
    (RAW / "samples.json").write_text(json.dumps(samples, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    print("\nMEDIANS")
    for variant, items in samples.items():
        line = {"variant": variant, "n": len(items)}
        for field in FIELDS + ("budget_tokens",):
            values = [item.get(field) for item in items
                      if isinstance(item.get(field), (int, float))]
            if values:
                line[field] = statistics.median(values)
        print(json.dumps(line, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
