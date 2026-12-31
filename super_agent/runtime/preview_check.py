"""Independent console compatibility check for the same immutable delivery."""
import base64
import json
from pathlib import Path
import time

from ..web_api.access import PREVIEW_HEADERS, SECURITY_HEADERS
from .browser_runner import static_path
from .dashboard_dom import entry_for
from .review_sandbox import static_preview
from .tool_artifacts import ToolArtifacts
from .verification_environment import acquire

WEB = Path(__file__).resolve().parents[1] / "web"
if not (WEB / "index.html").is_file():
    WEB = WEB.parent.parent / "web"

_REASONS = {
    "resource": "预览资源加载失败或受隔离策略限制",
    "script": "预览页面出现脚本异常",
    "blank": "预览未显示可见内容或画布未绘制",
    "input": "画布和提示文字在空格操作后均未变化",
    "isolation": "预览隔离检查未通过",
    "environment": "浏览器验收环境不可用、超时或返回异常",
    "permission": "缺少运行网页验收的授权",
    "snapshot": "网页入口或资源未通过快照筛选或大小检查",
}


def preview_entry(files, baseline, plan):
    declared = [path for step in plan.get("steps", []) for path in step.get("artifacts", [])
                if path.endswith(".html")]
    pages = sorted(p for p in files if p.endswith(".html") and not Path(p).name.startswith(("test", "__")))
    if not pages or not (declared or any(static_path(p) and files.get(p) != baseline.get(p)
                                         for p in files.keys() | baseline.keys())):
        return None
    return entry_for(pages, declared) or entry_for(pages) or pages[0]


def probe_files(files, entry):
    from ..web_api.schema import Preview

    manifest = {"files": {name: base64.b64encode(content) for name, content in files.items()}}
    assets = ToolArtifacts(".", None).entries(manifest, web=True)
    page = Preview.model_validate(static_preview(assets, entry)).model_dump(exclude_unset=True)
    payload = dict(page=page, headers=SECURITY_HEADERS,
                   frame_headers=SECURITY_HEADERS | PREVIEW_HEADERS)
    return {"bundle.json": json.dumps(payload, ensure_ascii=False).encode(),
            "dashboard.html": (WEB / "index.html").read_bytes(),
            "preview.html": (WEB / "preview.html").read_bytes()}


def run_preview(tools, entry):
    result = dict(entry=entry, snapshot_sha256=tools.identity, status="unverified")
    code = "permission"
    if tools.authorized:
        try:
            tools.check()
            code = "snapshot"
            upload = probe_files(tools.files, entry)
            code = "environment"
            program = Path(__file__).with_name("preview_runner.py").read_text(encoding="utf-8")
            sid = acquire(tools.config, tools.client, timeout=90)
            try:
                tools.check()
                tools.client.upload_files(sid, upload)
                tools.check()
                timeout = 40 if tools.deadline is None else min(40, max(1, tools.deadline - time.monotonic()))
                response = tools.client.run_command(sid, ["python", "-I", "-B", "-c", program], "/workspace", timeout)
            finally:
                tools.client.delete_sandbox(sid)
            tools.check()
            if response["exit_code"] == 0:
                observed = json.loads(response["stdout"])["preview"]
                if observed in ("focus", "space"):
                    return dict(result, status="passed", interaction=observed)
                if observed in _REASONS:
                    code = observed
        except InterruptedError:
            raise
        except Exception:
            # Do not expose sandbox logs, page text or local paths in the report.
            pass
    return dict(result, code=code, reason="控制台预览未通过，" + _REASONS[code] + "。请核对后复验原快照。")
