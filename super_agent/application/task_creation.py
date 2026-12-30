"""Shared transactional task, ticket, work-item and mandate issuance."""
import json
from uuid import uuid4

from ..domain.mandates import clamp_permissions, compute_expiry
from ..infrastructure.work_items import attach


def issue(db, config, *, task_id, event_id, thread_id, event, text, stamp, project_id,
          base_commit, work_id, requested):
    project = (db.execute("SELECT binding_version FROM projects WHERE id=?", (project_id,)).fetchone()
               if project_id else None)
    db.execute("INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,"
               "project_id,binding_version,base_commit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (task_id, event_id, event["repository"], event["actor"], text.splitlines()[0][:120], text,
                "queued", stamp, stamp, project_id, project["binding_version"] if project else 0, base_commit))
    db.execute("INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
               (task_id, thread_id, "queued", stamp, stamp))
    attach(db, task_id, work_id, project_id=project_id)
    permissions = list(clamp_permissions(requested, config))
    db.execute("INSERT INTO mandates(id,ticket_id,scope,permissions_json,expires_at,created_at) VALUES(?,?,?,?,?,?)",
               (uuid4().hex, task_id, event["repository"], json.dumps(permissions),
                compute_expiry(config.mandate_ttl_seconds), stamp))
    return work_id or task_id, permissions
