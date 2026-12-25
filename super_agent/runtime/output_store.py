"""Publish only the verified exportable snapshot, never the worker's repository."""
import io
from pathlib import Path
import re
import tempfile
import zipfile

from ..application.context_builder import redact_sensitive_text
from ..domain.errors import UserError
from .workspace_snapshot import safe_relative_posix_path


def archive_bytes(files):
    if not files:
        raise UserError("没有可导出的安全文件。")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    return buf.getvalue()


class OutputStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def publish(self, goal, work_id, number, ticket, digest, files, *, guard=None):
        if (not all(re.fullmatch("[a-f0-9]{32}", value) for value in (work_id, ticket))
                or not re.fullmatch("[a-f0-9]{64}", digest) or type(number) is not int or number < 1):
            raise UserError("交付版本信息无效。")
        title = re.sub(r"[^\w-]+", "-", redact_sensitive_text(goal, max_chars=120))[:32].strip("-_") or "项目"
        project = self.root / f"{title}-{work_id[:8]}"
        version = project / f"v{number:03d}-{ticket[:8]}-{digest[:8]}"
        if version.resolve() != version:
            raise UserError("输出路径含有重定向，已停止导出。")
        if version.exists():
            if not (version / "project").is_dir() or not (version / "delivery.zip").is_file():
                raise UserError("交付目录已存在且内容不完整，未覆盖。")
            return version
        project.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=project, prefix=".staging-") as tmp:
            stage = Path(tmp) / "bundle"
            stage.mkdir()
            (stage / "delivery.zip").write_bytes(archive_bytes(files))
            for name, content in files.items():
                rel = safe_relative_posix_path(name)
                if not rel or rel.as_posix() != name or ":" in name or any(
                        p.endswith((" ", ".")) or re.fullmatch(r"(?i)(?:con|aux|prn|nul|com\d|lpt\d)(?:\..*)?", p)
                        for p in rel.parts):
                    raise UserError("快照包含不安全的文件名。")
                target = stage / "project" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as handle:
                    handle.write(content)
            from contextlib import nullcontext
            with guard() if guard else nullcontext():
                if version.exists():
                    if not (version / "project").is_dir() or not (version / "delivery.zip").is_file():
                        raise UserError("交付目录已存在且内容不完整，未覆盖。")
                    return version
                stage.rename(version)
        return version
