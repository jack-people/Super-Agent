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
