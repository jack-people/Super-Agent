"""Optional per-worker timing. Set SA_TIMING_DIR to a trusted diagnostics directory."""
from contextvars import ContextVar
from functools import wraps
import json
import logging
import os
from pathlib import Path
import time
import uuid

_trace = ContextVar("worker_timing", default=None)


def tool_kind(name):
    if name in {"read_file", "write_file", "list_files", "edit_file", "apply_patch",
                "search_text", "get_diff", "list_symbols", "find_symbol", "repo_map",
                "run_command", "run_check"}:
        return "sandbox"
    if name.startswith("memory_") or name in {"update_task_state", "plan_read", "read_artifact"}:
        return "local"
    return "other"


def mark_timing(event, *, bundle=None, **metrics):
    trace = _trace.get()
    if trace is None:
        return
    start, events = trace
    if bundle is not None:
        metrics.update(files=len(bundle), upload_bytes=sum(map(len, bundle.values())))
    events.append(dict(event=event, ms=round((time.perf_counter() - start) * 1000, 3), **metrics))


def measure_worker(execute):
    @wraps(execute)
    def measured(self, task):
        directory = os.getenv("SA_TIMING_DIR")
        if not directory or self.engine.config.executor_mode != "direct_model":
            return execute(self, task)
        events = []
        origin = task.pop("_timing_claim", None)
        if origin is not None:
            events.append({"event": "claimed", "ms": 0})
        token = _trace.set((origin or time.perf_counter(), events))
        try:
            mark_timing("worker_entry", context=self.engine.config.context_management_enabled)
            return execute(self, task)
        except Exception:
            mark_timing("worker_error")
            raise
        finally:
            _trace.reset(token)
            try:
                folder = Path(directory)
                folder.mkdir(exist_ok=True, parents=True)
                path = folder / (uuid.uuid4().hex + ".json")
                with path.open("x", encoding="utf8") as output:
                    json.dump({"schema": 1, "events": events}, output, allow_nan=False)
            except (OSError, ValueError, TypeError):
                logging.warning("Worker timing unavailable")
    return measured
