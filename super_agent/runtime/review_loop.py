"""Bounded recovery for one immutable, authorized delivery. No cross-task verdict cache."""
from collections import Counter

from .acceptance import assess, excerpt, finish_review, judge_batch, judgement_problem
from .probe_guard import script_id
from .probe_rewrite import bound
from .probe_repair import MAX_DIAGNOSES, direction_assertion, repair_probe


def _cleanup_failed(checks):
    return any(c.get("cleanup_failed") or c["profile"].endswith("_cleanup") for c in checks)


def should_revise(history, review, number, limit):
    """Separate the developer's revision budget from read-only verifier recovery."""
    if review["status"] not in ("rejected", "unavailable"):
        return False
    defects = [i for i in review.get("items", []) if i.get("failure_kind") == "product"
               and i["status"] == "failed" and not i.get("blocked")]
    if not defects and review["status"] != "rejected":
        return False
    if review.get("automation", {}).get("stop") == "cancelled" or _cleanup_failed(review.get("checks", [])):
        return False
    if defects and any(i["status"] != "passed" and i not in defects for i in review["items"]):
        review["product_feedback"] = "\n".join(
            f"{i['id']} {i['expected']}。{i['actual']}。{i['fix']}" for i in defects)
    rounds = [*history[-2:], review]
    scores = [r.get("counts", {}).get("passed", -1) for r in rounds]
    if len(scores) == 3 and scores[0] >= scores[1] >= scores[2]:
        review.setdefault("automation", {"rounds": []})["stop"] = "revision_stalled"
        review["reason"] = "连续两次开发返修未增加通过项，停止自动返修。\n" + review["reason"]
        return False
    if review.get("automation"):
        review["automation"]["stop"] = "revise" if number <= limit else "revision_limit"
    return number <= limit


def check_key(record):
    # Several execution-book cases can share the same sandbox profile.
    return "case:" + record["case_id"] if record.get("case_id") else record["profile"]


def _group_cases(plan, records):
    cases = {r["case_id"]: r for r in records if r.get("case_id")}
    for ac in plan["criteria"]:
        ids = [c["id"] for c in plan.get("cases", []) if c["criterion"] == ac["id"]]
        if not ids:
            continue
        states = [cases.get(key, {}).get("status", "not_verified") for key in ids]
        status = "passed" if all(s == "passed" for s in states) else "failed"
        if any(s not in ("passed", "failed") for s in states):
            status = "error"
        outcomes = {}
        for n, (key, state) in enumerate(zip(ids, states), 1):
            outcome = {"outcome": "ok" if state == "passed" else state}
            outcomes[f"case:{ac['id']}:{n}"] = outcome
            outcomes[f"case:{key}:1"] = outcome
        yield dict(profile="functional_" + ac["id"], status=status, output="逐条复测完成",
                   cases=outcomes, case_ids=ids)


def _equivalent(before, after):
    """Only unittest's elapsed time can vary without changing the observations."""
    def content(row):
        ignored = {"at", "correction"}
        if row.get("observation_sha256"):
            ignored.update(("output_sha256", "output", "actual"))
        return {k: v for k, v in row.items() if k not in ignored}
    return content(before) == content(after)


def _references(checks):
    return [ref for row in checks for ref in (row["profile"], *row.get("cases", {}))]


def _observations(record):
    """Keep code for recovery locally. Send outcomes, not methods, to the final judge."""
    result = {k: v for k, v in record.items()
              if k not in ("test_code", "method_review", "diagnostics", "correction")}
    proof = result.get("contract_evidence")
    if isinstance(proof, dict):
        trials = []
        for trial in proof.get("trials", []):
            t = dict(trial)
            observed = dict(t.get("observations") or {})
            prep = observed.get("preparation")
            if isinstance(prep, dict):
                observed["preparation"] = {k: v for k, v in prep.items() if k not in ("driver", "program")}
                t["observations"] = observed
            trials.append(t)
        result["contract_evidence"] = {**{k: v for k, v in proof.items() if k != "attempts"}, "trials": trials}
    return result


def _batch_evidence(evidence, batch):
    """Keep shared checks and the current batch's actual evidence."""
    ids = {ac["id"] for ac in batch}
    profiles = {"functional_" + key for key in ids}
    cases = {case["id"] for case in evidence.get("approved_report", {}).get("cases", [])
             if case["criterion"] in ids}
    checks = [_observations(c) for c in evidence["independent_checks"]
              if (c["case_id"] in cases if c.get("case_id") else
                  not c["profile"].startswith("functional_") or c["profile"] in profiles)]
    refs = set(_references(evidence["independent_checks"]))
    common = [ref for ref in evidence["evidence_ids"] if ref not in refs]
    return dict(evidence, independent_checks=checks, evidence_ids=common + _references(checks))


def _judge(result, evidence, visible, gateway, cancelled, reuse):
    plan, checks = result["plan"], result["checks"]
    pending = [a for a in plan["criteria"] if a["id"] not in reuse]
    items = dict(reuse)
    for start in range(0, len(pending), 3):
        if cancelled():
            raise InterruptedError
        batch = pending[start:start + 3]
        data = _batch_evidence(evidence, batch)
        try:
            rows = judge_batch(gateway, data, batch, visible, result["reads"], cancelled) or {}
        except Exception as exc:
            rows = {}
            result["judge_diagnostics"].append(dict(ids=[a["id"] for a in batch],
                                                    error=excerpt(f"{type(exc).__name__}: {exc}", 300)))
        for ref, chunk in data.get("chunks", {}).items():
            evidence.setdefault("chunks", {})[ref] = chunk
            if ref not in evidence["evidence_ids"]:
                evidence["evidence_ids"].append(ref)
        for ac in batch:
            row = rows.get(ac["id"])
            problem = judgement_problem(row, data)
            if problem:
                result["judge_diagnostics"].append(dict(ids=[ac["id"]], error=problem))
            item = assess(ac, row, data, checks)
            item.update(snapshot_sha256=result["snapshot_sha256"], version=plan["version"])
            # A static verdict cannot override a broken supplemental observation.
            probe = next((c for c in checks if c["profile"] == "functional_" + ac["id"]), None)
            if probe and item["status"] == "passed" and probe["status"] != "passed":
                item.update(status="unverified", blocked=True, failure_kind="uncertain",
                            actual=excerpt(probe["output"], 500), fix="缺少对应检查通过的证据")
            items[ac["id"]] = item
    result["items"] = [items[a["id"]] for a in plan["criteria"]]
    return [a["id"] for a in pending]


def _reusable(previous, current, evidence, items, owners, expanded):
    changed, refs = set(), set()
    before = {check_key(c): c for c in previous}
    after = {check_key(c): c for c in current}
    for key in before.keys() | after.keys():
        if key in before and key in after and _equivalent(before[key], after[key]):
            continue
        changed.add(owners.get(key, key))
        refs.update(_references([m[key] for m in (before, after) if key in m]))
    keep = {}
    for item in items:
        if item["id"] in changed or item["id"] in expanded or refs.intersection(item["evidence"]):
            continue
        if item["status"] != "passed":
            # A different criterion's correction cannot turn an unchanged failure into a pass.
            keep[item["id"]] = item
            continue
        # Re-evaluate the evidence contract against the current run even for a cache hit.
        if assess(item, item, evidence, current)["status"] == "passed":
            keep[item["id"]] = item
    return keep


def _additional_context(items, visible, evidence, reads):
    """Use the judge's existing two-read allowance to expose omitted text for a static check."""
    expanded = set()
    for item in items:
        if len(reads) >= 2:
            break
        if (item["method"] != "inspect" or item["failure_kind"] != "uncertain"
                or not item["evidence"]):
            continue
        cited = [ref[5:] for ref in item["evidence"] if ref.startswith("file:")]
        for path in dict.fromkeys([*cited, *visible]):
            if path not in visible:
                continue
            preview = evidence["changed_text"].get(path, "")
            text = excerpt(visible[path].decode("utf-8", "replace"), 0)
            if preview == text:
                continue
            offset = max(0, len(text) - 4000)
            read = dict(path=path, offset=offset)
            if read in reads or text[offset:] in preview:
                continue
            reads.append(read)
            evidence.setdefault("chunks", {})[f"chunk:{len(reads)}"] = dict(read, text=text[offset:])
            expanded.add(item["id"])
            break
    return expanded


def _recover(items, records, plan, generator, previews, browser, cancelled, history, attempts):
    """Only the verifier's own generated tests may be patched; product files are never writable."""
    selected, replacements, observations = set(), {}, []
    by_id = {item["id"]: item for item in items}
    cases = {case["id"]: case for case in plan.get("cases", [])}
    for ac in plan["criteria"]:
        key = ac["id"]
        item = by_id[key]
        kind = item["failure_kind"]
        if item["status"] == "passed" or kind not in ("test_script", "uncertain"):
            continue
        profile = "functional_" + key
        # A missing/malformed model answer is not a diagnosis of a faulty test.
        if not item["evidence"] and item["actual"] == "未收到完整有效的判定":
            continue
        if (browser and not cases and ac["method"] == "inspect" and
                (not attempts[profile] or not bound(plan, ac) and attempts[profile] < 2)):
            attempts[profile] += 1
            selected.add(profile)
            observations.append(dict(item, status="unverified", failure_kind="uncertain"))
            continue
        for record in records:
            case = cases.get(record.get("case_id"))
            if (case and case["criterion"] != key) or (not case and record["profile"] != profile):
                continue
            name = check_key(record)
            if (record.get("frozen") or record.get("contract_failure") or record.get("repair_stop")
                    or not record.get("test_code") or not case and not bound(plan, ac)
                    and (attempts[name] >= MAX_DIAGNOSES or record.get("coverage_gap"))
                    or record["status"] not in ("failed", "passed", "zero_tests", "all_skipped")):
                continue
            if case and record["status"] == "passed" and any(
                    c.get("case_id") in cases and cases[c["case_id"]]["criterion"] == key
                    and c["status"] != "passed" for c in records):
                continue
            if cancelled():
                raise InterruptedError
            attempts[name] += 1
            hint = item["actual"] + " " + item["fix"]
            try:
                prior = [h for h in history if check_key(h["previous"]) == name]
                hint = "\n".join([hint, *(h["reason"] for h in prior)])
                diagnosed = dict(record, coverage_gap=True) if record["status"] == "passed" else record
                patch = repair_probe(generator, plan, dict(ac, case=case) if case else ac, previews, diagnosed, hint,
                                     previous={script_id(h["previous"]["test_code"]) for h in prior})
            except Exception:
                patch = None
            if not patch:
                continue
            code, reason = patch
            history.append(dict(id=key, reason=reason, previous=record))
            selected.add(name)
            replacements[name] = code
    return selected, replacements, observations


def complete_review(result, evidence, visible, previews, run, gateway, generator, cancelled, *, allowed, browser):
    """Incremental passes are internal. Only a fresh full check set may authorize delivery."""
    plan = result["plan"]
    owners = {"functional_" + a["id"]: a["id"] for a in plan["criteria"]}
    owners.update({"case:" + c["id"]: c["criterion"] for c in plan.get("cases", [])})
    records = result["checks"]
    common_refs = list(evidence["evidence_ids"])
    history = result.setdefault("probe_repairs", [])
    attempts = Counter(check_key(h["previous"]) for h in history)
    result["judge_diagnostics"] = []
    trace = result["automation"] = dict(rounds=[], stop="", final_full=False)
    active = bool(plan.get("requirements") and allowed and not plan.get("frozen"))
    previous, selected, stalled, last_passed = [], None, 0, None
    expanded = set()
    # A manual recheck may already have repaired this precondition before entering the loop.
    corrected = any(direction_assertion(plan, {}, h["previous"]) for h in history if h.get("previous"))
    stage = "incremental" if corrected else "initial"
    try:
        while True:
            if cancelled():
                raise InterruptedError
            executed = [check_key(c) for c in records] if selected is None else sorted(selected)
            probes = {check_key(c): c["test_code"] for c in records if c.get("test_code")}
            # Recreate only transient sandbox failures. Never retry denial, unsupported commands or cleanup.
            transient = {check_key(c) for c in records if c["status"] in ("error", "timeout")
                         and c["profile"] != "case_evidence"
                         and (selected is None or check_key(c) in selected)
                         and c.get("exit_code") not in (126, 127)
                         and (not c["profile"].startswith("functional_") or c.get("test_code"))
                         and (not c.get("case_id") or c.get("test_code") or c["profile"] == "python_compile")}
            if active and transient and not _cleanup_failed(records) and not cancelled():
                fresh = run(probes, transient, dict(items=[]))
                if {check_key(c) for c in fresh} == transient:
                    replacements = {check_key(c): c for c in fresh}
                    records = [replacements.get(check_key(c), c) for c in records]
                    trace.setdefault("environment_retries", []).extend(sorted(transient))
                else:
                    records.extend(c for c in fresh if check_key(c) not in transient)
            checks = [*records, *_group_cases(plan, records)]
            if any(c.get("snapshot_sha256") and c["snapshot_sha256"] != result["snapshot_sha256"] for c in checks):
                result.update(status="unavailable", approved=False, reason="检查快照不一致，需要重新验证")
                trace["stop"] = "snapshot_mismatch"
                break
            for record in checks:
                record.update(snapshot_sha256=result["snapshot_sha256"], version=plan["version"])
            result["checks"] = evidence["independent_checks"] = checks
            evidence["evidence_ids"] = common_refs + list(evidence.get("chunks", {})) + _references(checks)
            keep = _reusable(previous, checks, evidence, result["items"], owners, expanded)
            judged = _judge(result, evidence, visible, gateway, cancelled, keep)
            finish_review(result)
            failed = [i["id"] for i in result["items"] if i["status"] != "passed"]
            trace["rounds"].append(dict(stage=stage, executed=executed, judged=judged,
                                        reused=sorted(k for k in keep if k not in failed), pending=failed))
            if cancelled():
                raise InterruptedError
            if result["approved"] and stage != "incremental":
                trace.update(stop="passed", final_full=True)
                break
            if stage == "final":
                trace["stop"] = "final_failed"
                break
            if (not active and not result["approved"]) or result["status"] == "rejected" or _cleanup_failed(checks) or any(
                    c["status"] in ("unsupported", "denied") for c in checks):
                trace["stop"] = "product" if result["status"] == "rejected" else "blocked"
                break
            previous = checks
            if result["approved"]:
                # Run every profile on a clean copy. Reuse only verdicts whose evidence still matches.
                stage, selected = "final", None
                expanded = set()
                required = Counter(map(check_key, records))
                records = run(probes, None, dict(items=[]))
                if Counter(map(check_key, records)) != required:
                    result.update(status="unavailable", approved=False, reason="最终检查集合发生变化")
                    trace["stop"] = "incomplete"
                    break
                continue
            passed = result["counts"]["passed"]
            if last_passed is not None:
                stalled = stalled + 1 if passed <= last_passed else 0
            last_passed = passed
            if stalled >= 2 and not plan.get("cases") and not any(bound(plan, ac) for ac in plan["criteria"]):
                trace["stop"] = "stalled"
                break
            selected, edits, observations = _recover(
                result["items"], records, plan, generator, previews, browser, cancelled, history, attempts)
            expanded = (set() if observations else
                        _additional_context(result["items"], visible, evidence, result["reads"]))
            if not selected and not expanded:
                trace["stop"] = "no_action"
                break
            probes.update(edits)
            for item in observations:
                probes.pop("functional_" + item["id"], None)
            fresh = run(probes, selected, dict(items=observations)) if selected else []
            if cancelled():
                raise InterruptedError
            if Counter(map(check_key, fresh)) != Counter(sorted(selected)):
                trace["stop"] = "incomplete"
                break
            updates = {check_key(c): c for c in fresh}
            for key, row in updates.items():
                if key in edits:
                    row["correction"] = next(h["reason"] for h in reversed(history) if h["id"] == owners[key])
            records = [updates.pop(check_key(c), c) for c in records] + list(updates.values())
            stage = "incremental"
    except InterruptedError:
        result.update(status="unavailable", approved=False, reason="验收已中断")
        trace["stop"] = "cancelled"
    if trace["stop"] == "stalled":
        result["reason"] = "连续两轮未增加通过项，停止自动复验。\n" + result["reason"]
    result["evidence"] = {k: evidence[k] for k in ("diff_preview", "changed_text", "file_manifest", "evidence_ids")}
    result["evidence"]["chunks"] = evidence.get("chunks", {})
    if "answer" in common_refs:
        result["evidence"]["answer"] = evidence["worker_claim"]
    return result
