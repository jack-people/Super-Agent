"""Synthetic server-side task bindings for memory publication tests."""
from super_agent.domain.clock import now


def bind_task(store, task, *, repo="owner/repo", actor="alice", project="project-1"):
    stamp = now()
    with store.tx() as db:
        db.execute(
            "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
            "VALUES(?,'manual',?,?,'{}','accepted','test',?,?)", (task, task, repo, task, stamp))
        db.execute(
            "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,project_id) "
            "VALUES(?,?,?,?,'example','example','queued',?,?,?)", (task, task, repo, actor, stamp, stamp, project))
