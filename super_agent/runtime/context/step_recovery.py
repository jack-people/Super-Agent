"""Host-owned call accounting for repairs within one execution round."""
from dataclasses import asdict, dataclass

REPAIRABLE = frozenset({
    "ARTIFACT_REFS_MISSING", "VERIFIER_REVISION", "CASE_FAILED", "CHECK_FAILED", "BASIC_CHECK_FAILED",
})


@dataclass
class StepRecovery:
    limit: int = 0
    used: int = 0
    step_id: str = ""
    instruction_version: int = 0
    reason_code: str = ""
    reason: str = ""

    def bind_limit(self, limit: int):
        # A resumed round may be tightened, but never gets a fresh allowance.
        self.limit = max(self.used, min(self.limit, limit)) if self.limit else limit
        if not limit:
            self.clear_step()

    def remaining(self, ordinary_limit: int, total: int) -> int:
        if self.step_id:
            return max(0, self.limit - self.used)
        return max(0, ordinary_limit - (total - self.used))

    def begin(self, result, state) -> bool:
        """A failed submission can change the active pool, never replenish it."""
        code = result.get("reason_code")
        step_id = result.get("step_id")
        if (not self.limit or result.get("ok") or not step_id
                or code not in REPAIRABLE
                or (code != "ARTIFACT_REFS_MISSING" and result.get("status") != "failed")
                or state.finished or state.suspended or state.readonly
                or state.current_step.get("id") != step_id):
            return False
        self.step_id = step_id
        self.instruction_version = state.instruction_version
        self.reason_code = code
        self.reason = str(result.get("reason") or code)[:1500]
        return True

    def clear_step(self):
        self.step_id = self.reason_code = self.reason = ""
        self.instruction_version = 0

    def snapshot(self):
        return asdict(self)

    @classmethod
    def restore(cls, data, calls_used):
        if data is None:
            return cls()
        if not isinstance(data, dict) or set(data).difference(cls.__dataclass_fields__):
            raise ValueError("invalid step repair checkpoint")
        result = cls(**data)
        if (type(result.limit) is not int or type(result.used) is not int
                or not 0 <= result.used <= min(result.limit, calls_used) or result.limit > 24
                or type(result.instruction_version) is not int
                or not all(isinstance(s, str) for s in (result.step_id, result.reason_code, result.reason))
                or len(result.reason) > 1500
                or (result.step_id and (not result.limit or result.instruction_version < 1
                                       or result.reason_code not in REPAIRABLE))):
            raise ValueError("invalid step repair checkpoint")
        return result
