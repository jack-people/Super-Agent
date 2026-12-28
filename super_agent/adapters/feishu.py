"""Feishu application bot transport and durable WebSocket inbox.

Run by the main CLI when feishu_enabled is configured. Credentials are read
from environment variables and are never included in local HTTP payloads.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

from ..config import Config
from ..domain.errors import UserError
from ..ports.channels import DeliveryReceipt

_ID = re.compile(r"[A-Za-z0-9_-]{1,160}")
FEISHU_THREAD_RE = re.compile(r"^feishu:(oc_[A-Za-z0-9_-]+):(om_[A-Za-z0-9_-]+)$")


def normalize_message(data, config):
    """Admit only allowlisted humans, chats, text and explicit bot mentions."""
    if not isinstance(data, dict) or not isinstance(data.get("header"), dict) or data["header"].get("event_type") != "im.message.receive_v1":
        return None
    event = data.get("event") or {}
    if not isinstance(event, dict):
        return None
    sender = event.get("sender") or {}
    message = event.get("message") or {}
    if not isinstance(sender, dict) or not isinstance(message, dict):
        return None
    actor = "feishu:" + str((sender.get("sender_id") or {}).get("open_id") or "")
    chat = message.get("chat_id")
    if sender.get("sender_type") != "user" or actor not in config.allowed_actors or chat not in config.feishu_allowed_chats:
        return None
    if message.get("message_type") != "text":
        return None
    mid = message.get("message_id")
    parent = message.get("parent_id")
    root = message.get("root_id") or parent or mid
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in (mid, root)):
        return None
    if parent and (not isinstance(parent, str) or not re.fullmatch(r"om_[A-Za-z0-9_-]{1,157}", parent)):
        return None
    if not mid.startswith("om_") or not root.startswith("om_"):
        return None
    chat_type = message.get("chat_type")
    mentions = message.get("mentions") or []
    bot_mentions = [
        mention for mention in mentions
        if isinstance(mention, dict) and config.feishu_bot_open_id
        and (mention.get("id") or {}).get("open_id") == config.feishu_bot_open_id
    ]
    if chat_type != "p2p" and (chat_type != "group" or not bot_mentions):
        return None
    try:
        body = json.loads(message.get("content") or "{}")
    except (TypeError, ValueError):
        return None
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str):
        return None
    for mention in bot_mentions:
        key = mention.get("key")
        if isinstance(key, str) and key:
            text = text.replace(key, "")
    text = text.strip()
    if not text or len(text) > 12000:
        return None
    return {
        "source": "feishu", "external_id": mid, "repository": config.repository,
        "actor": actor, "kind": "comment" if root != mid else "issue",
        "thread_key": f"feishu:{chat}:{root}", "text": text, "addressed": True,
        **({"feishu_parent_id": parent} if parent and parent != root else {}),
    }


class FeishuRejected(RuntimeError):
    """Feishu explicitly declined a request, as opposed to an unknown send outcome."""


class FeishuAppClient:
    """Minimal tenant-token and message-reply API client."""
    def __init__(self):
        self.app_id = os.environ.get("SUPER_AGENT_FEISHU_APP_ID", "").strip()
        self.secret = os.environ.get("SUPER_AGENT_FEISHU_APP_SECRET", "").strip()
        self.token = ""
        self.expires = 0
        self.lock = threading.Lock()

    @staticmethod
    def _post(path, payload, token=""):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            "https://open.feishu.cn/open-apis/" + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if status in (400, 401, 403, 404):
                raise FeishuRejected(f"Feishu HTTP {status}") from None
            raise RuntimeError(f"Feishu HTTP {status}") from None
        if not isinstance(data, dict) or data.get("code") != 0:
            code = data.get("code") if isinstance(data, dict) else "invalid_response"
            if isinstance(code, int) and code != 0:
                raise FeishuRejected(f"Feishu API code {code}")
            raise RuntimeError("Invalid Feishu response")
        return data

    def _access_token(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                if not self.app_id or not self.secret:
                    raise UserError("Feishu application credentials are missing")
                result = self._post("auth/v3/tenant_access_token/internal", {
                    "app_id": self.app_id, "app_secret": self.secret,
                })
                self.token = result["tenant_access_token"]
                self.expires = time.monotonic() + max(0, int(result["expire"]) - 120)
            return self.token

    def reply(self, message_id, card, dedupe_key):
        token = self._access_token()
        try:
            return self._post(f"im/v1/messages/{message_id}/reply", {
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
                "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, dedupe_key)),
                "reply_in_thread": True,
            }, token)
        except RuntimeError:
            self.expires = 0
            raise

    def send_report(self, chat_id, card, dedupe_key):
        """Return None only when no card was sent. Never double-send after a timeout."""
        try:
            token = self._access_token()
        except (UserError, RuntimeError, OSError, ValueError, KeyError):
            return None
        try:
            result = self._post("im/v1/messages?receive_id_type=chat_id", {
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
                "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, dedupe_key)),
            }, token)
        except FeishuRejected:
            self.expires = 0
            return None
        data = result.get("data")
        return data["message_id"] if isinstance(data, dict) and isinstance(data.get("message_id"), str) else ""

    def quoted_report(self, chat_id, message_id):
        """Read only the referenced bot card. No history enumeration or content persistence."""
        if not re.fullmatch(r"om_[A-Za-z0-9_-]{1,157}", message_id):
            return None
        try:
            req = urllib.request.Request(
                f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}",
                headers={"Authorization": "Bearer " + self._access_token()},
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.load(response)
            if data.get("code") != 0:
                return None
            for item in data["data"]["items"]:
                if (item.get("message_id") == message_id and item.get("chat_id") == chat_id
                        and item.get("msg_type") == "interactive" and not item.get("deleted")
                        and item.get("sender", {}).get("sender_type") == "app"):
                    labels = set(re.findall(r"(?:需求分析报告|任务执行书)\s+(V\d+-[0-9a-f]{10})\b",
                                            item["body"]["content"]))
                    return labels.pop() if len(labels) == 1 else None
        except (OSError, ValueError, KeyError, RuntimeError, TypeError, AttributeError):
            return None
        return None


class FeishuAppChannel:
    name = "feishu_app"

    def __init__(self, client=None):
        self.client = client or FeishuAppClient()

    def deliver(self, delivery):
        payload = json.loads(delivery.get("payload_json") or "{}")
        target = FEISHU_THREAD_RE.fullmatch(str(payload.get("thread_key") or ""))
        if target is None:
            return DeliveryReceipt(delivered=True, detail="event belongs to another channel")
        response = self.client.reply(
            target.group(2), payload["feishu_card"], delivery["dedupe_key"],
        )
        return DeliveryReceipt(
            delivered=True, external_ref=response.get("data", {}).get("message_id", ""),
        )


class FeishuInbox:
    """Persist before acknowledging the platform, replaying safely after restarts."""
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        for table in ("inbox", "inbox_receipts"):
            self.db.execute(
                f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY,payload TEXT NOT NULL,"
                "status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,"
                "retry_at REAL NOT NULL DEFAULT 0,last_error TEXT)"
            )
        self.db.commit()

    def put(self, event):
        with self.lock, self.db:
            values = (event["external_id"], json.dumps(event, ensure_ascii=False))
            inserted = self.db.execute("INSERT OR IGNORE INTO inbox(id,payload) VALUES(?,?)", values)
            if inserted.rowcount:
                self.db.execute("INSERT INTO inbox_receipts(id,payload) VALUES(?,?)", values)

    def dispatch_once(self, send, *, receipt=False):
        table = "inbox_receipts" if receipt else "inbox"
        with self.lock:
            row = self.db.execute(
                f"SELECT id,payload,attempts FROM {table} WHERE status='pending' AND retry_at<=? ORDER BY rowid LIMIT 1",
                (time.time(),),
            ).fetchone()
        if row is None:
            return False
        try:
            send(json.loads(row[1]))
        except Exception as error:
            # Preserve the pending event across network and server failures.
            with self.lock:
                self.db.execute(
                    f"UPDATE {table} SET attempts=attempts+1,retry_at=?,last_error=? WHERE id=?",
                    (time.time() + min(60, 2 ** min(row[2], 6)), type(error).__name__, row[0]),
                )
                self.db.commit()
            return False
        with self.lock:
            self.db.execute(f"UPDATE {table} SET status='delivered',last_error=NULL WHERE id=?", (row[0],))
            self.db.commit()
        return True

    def close(self):
        with self.lock:
            self.db.close()


def check_dependencies():
    if not all(os.environ.get(name, "").strip() for name in (
        "SUPER_AGENT_FEISHU_APP_ID", "SUPER_AGENT_FEISHU_APP_SECRET",
    )):
        raise UserError("Configure SUPER_AGENT_FEISHU_APP_ID and SUPER_AGENT_FEISHU_APP_SECRET")
    try:
        import lark_oapi  # noqa: F401
    except ImportError:
        raise UserError("Run pip install '.[feishu]' from the project root to enable Feishu input") from None


def main():
    check_dependencies()
    import lark_oapi as lark

    config = Config(**json.loads(os.environ["SUPER_AGENT_FEISHU_CONFIG"]))
    state = Path(os.environ["SUPER_AGENT_FEISHU_STATE_DIR"])
    state.mkdir(parents=True, exist_ok=True)
    # A second receiver must not dispatch the same durable inbox concurrently.
    from ..infrastructure.process_lock import StateLock
    state_lock = StateLock(state, lock_name="feishu.lock")
    inbox = FeishuInbox(state / "feishu-inbox.sqlite")
    receipt_client = FeishuAppClient()
    receipt_ready = threading.Event()

    def receive(data):
        event = normalize_message(json.loads(lark.JSON.marshal(data)), config)
        if event is not None:
            inbox.put(event)
            receipt_ready.set()

    def authorized(event):
        target = FEISHU_THREAD_RE.fullmatch(event["thread_key"])
        return target and target.group(1) in config.feishu_allowed_chats and event["actor"] in config.allowed_actors

    def acknowledge(event):
        if authorized(event):
            from ..application.intent import local_intent
            intent, _ = local_intent(event)
            message = {"progress": "收到，正在查询任务记录。", "pause": "收到，正在核对暂停请求。",
                       "release": "收到，正在检查恢复条件。", "resume": "收到，正在核对已有进度。", "update": "收到，正在核对补充要求。",
                       "cancel": "收到，正在核对取消请求。"}.get(intent, "已收到，正在处理。")
            receipt_client.reply(event["external_id"], {
                "elements": [{"tag": "markdown", "content": message}],
            }, "feishu:receipt:" + event["external_id"])

    def send(event):
        # Recheck authorization when replaying entries saved under an older config.
        if not authorized(event):
            return
        request = urllib.request.Request(
            os.environ["SUPER_AGENT_FEISHU_LOCAL_URL"] + "/api/feishu/events",
            data=json.dumps(event, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "X-Super-Agent-Token": os.environ["SUPER_AGENT_TOKEN"]},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.load(response)
            if result.get("decision") not in ("accepted", "reopened", "continued", "clarify", "ignored", "rejected", "answered", "inspect"):
                raise RuntimeError("Local event admission returned an invalid response")

    def drain():
        while True:
            inbox.dispatch_once(send)
            time.sleep(0.2)

    worker = threading.Thread(target=drain, name="feishu-inbox", daemon=True)
    def drain_receipts():
        while True:
            receipt_ready.wait(timeout=0.2)
            receipt_ready.clear()
            while inbox.dispatch_once(acknowledge, receipt=True):
                pass

    threading.Thread(target=drain_receipts, name="feishu-receipts", daemon=True).start()
    worker.start()
    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(receive).build()
    client = lark.ws.Client(
        os.environ["SUPER_AGENT_FEISHU_APP_ID"], os.environ["SUPER_AGENT_FEISHU_APP_SECRET"],
        event_handler=handler, log_level=lark.LogLevel.ERROR,
    )
    try:
        client.start()
    finally:
        state_lock.close()


if __name__ == "__main__":
    main()
