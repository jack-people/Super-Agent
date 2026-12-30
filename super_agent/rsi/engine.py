"""RSI foundations: metrics and controlled experiment records; no self-modifying rollout."""
from ..domain.errors import UserError

from ..ports.repositories import Repository


class RSIEngine:
    def __init__(self, store: Repository):
        self.store = store

    def snapshot(self):
        return self.store.metrics_snapshot()

    def findings(self, config, actor, project=""):
        from .observations import findings
        return findings(self.store, config, actor, project)

    def reflect(self, config, actor, project="", *, session=None):
        from .planner import propose
        return propose(self.findings(config, actor, project), session=session)

    def dataset(self, config, actor, project=""):
        from .diagnostics import dataset
        return dataset(self.findings(config, actor, project))

    def compare_regression(self, config, actor, project, *, attempt_ref, fix, current, regression):
        """Compare one visible failure to operator-supplied, independently reviewed evidence."""
        from .diagnostics import compare
        for row in self.findings(config, actor, project):
            for attempt in row["evidence"].get("diagnostics", {}).get("attempts", []):
                if attempt["ref"] == attempt_ref:
                    cause = attempt["codes"][0]
                    matched = (isinstance(regression, dict) and regression.get("attempt_ref") == attempt_ref
                               and current and regression.get("tested_revision") == current)
                    status = compare(cause, revision=fix, regression=regression if matched else None)
                    result = dict(assessment=status, cause=cause, attempt_ref=attempt_ref, automatic_rollout=False)
                    if status in ("fix_supported", "reproduced"):
                        result.update(fix=fix, tested_revision=current, evidence_ref=regression["evidence_ref"])
                    return result
        raise UserError("未找到可见的复盘批次")

    def capture(self):
        metrics = self.snapshot()
        metrics_id = self.store.record_metrics(metrics)
        return {"id": metrics_id, "metrics": metrics}

    def history(self, limit=50):
        return self.store.metrics_history(limit)

    def propose(self, name, hypothesis, baseline_version, variant):
        if not isinstance(name, str) or not name.strip() or len(name) > 160:
            raise UserError("experiment name must be 1-160 characters")
        if not isinstance(hypothesis, str) or not hypothesis.strip() or len(hypothesis) > 4000:
            raise UserError("hypothesis must be 1-4000 characters")
        if not isinstance(baseline_version, str) or not baseline_version.strip() or len(baseline_version) > 120:
            raise UserError("baseline_version must be 1-120 characters")
        if not isinstance(variant, dict):
            raise UserError("variant must be a JSON object")
        return self.store.create_experiment(name.strip(), hypothesis.strip(), baseline_version.strip(), variant)

    def evaluate(self, experiment_id, baseline_metrics, variant_metrics, notes=""):
        if str(experiment_id).startswith("rsi-"):
            raise UserError("受管实验只接受独立验证回执")
        if not isinstance(baseline_metrics, dict) or not isinstance(variant_metrics, dict):
            raise UserError("baseline_metrics and variant_metrics must be objects")
        self.store.evaluate_experiment(experiment_id, baseline_metrics, variant_metrics, notes)
        return {"id": experiment_id, "status": "needs_human_review", "automatic_rollout": False}

    def experiments(self):
        return self.store.experiments()
