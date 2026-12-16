"""Single capacity probe; invoked as a subprocess with an external timeout."""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import ContextStore, ContextSettings, JITContextManager, synthetic_text, ROOT  # noqa: E402
from super_agent.runtime.context.models import WorkItem  # noqa: E402

tokens = int(sys.argv[1])
path = HERE.parent / "cases" / "capacity" / f"{tokens}.sqlite"
manager = JITContextManager(ContextStore.sqlite(path),
                            ContextSettings(target_tokens=16000, soft_limit_tokens=12000,
                                            tool_preview_chars=3000),
                            task_id=f"CAP{tokens}", owner="cap")
manager.start_task(task_id=f"CAP{tokens}", goal="capacity", constraints=["keep API"],
                   acceptance=["ok"], user_prompt="capacity test",
                   instruction_event_id=f"cap-{tokens}",
                   first_step={"id": "S1", "objective": "load", "requires": [], "checks": []})
item = manager.memory.save(f"CAP{tokens}", info_type="tool_output",
                           content=synthetic_text(tokens, f"CAP_{tokens}", 7),
                           source_step="S1", source_version="v1")["id"]
pin_result = manager.memory.pin(f"CAP{tokens}", item, expires_step="S9", reason="capacity", step_id="S1")
if not pin_result.get("ok"):
    # Test fixture: place an oversized hard reference directly into the work set.
    info = manager.store.get_info(item)
    manager.store.replace_workset(
        f"CAP{tokens}", "S1",
        [WorkItem(f"CAP{tokens}", "S1", item, "L2", 1, info.est_tokens, 0)],
    )
try:
    assembly = manager.before_request([{"role": "system", "content": "sys"},
                                       {"role": "user", "content": "q"}], [], 1)
    result = {"target": tokens, "outcome": "assembled",
              "estimated_tokens": assembly.metrics["estimated_input_tokens"],
              "degraded": assembly.degraded}
except Exception as exc:
    result = {"target": tokens, "outcome": "blocked", "reason": str(exc)[:200],
              "metrics": getattr(exc, "metrics", {})}
print(json.dumps(result, ensure_ascii=False))
manager.store.close()
