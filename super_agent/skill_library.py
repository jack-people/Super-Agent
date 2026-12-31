"""Local SKILL.md packages. Store immutable versions as data, never extract or execute them."""
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import uuid
import zipfile
import zlib

from . import model_management as models
from .domain.errors import ModelSettingsConflict, UserError


MAX_PACKAGE = 1024 * 1024
MAX_FILES = 64
MAX_BODY = 12000
_BUILTINS = (
    ("requirements", "需求梳理", "梳理目标、边界、未决问题和验收条件。",
     "从用户原文提取目标、使用者和交付物。把明确要求与假设分开。列出影响范围、约束和非目标。"
     "把每个要求对应到一项可观察的验收条件。遇到会改变交付范围的歧义时提出具体问题，不代替用户确认。"),
    ("architecture", "架构设计", "分析项目结构、接口依赖与兼容性。",
     "先定位入口、调用链和数据归属。列出涉及的模块与接口，说明现有约束和可复用部分。"
     "给出改动顺序、失败时的恢复方式和验证点。标明需要迁移的数据及已有调用方受到的影响。"),
    ("frontend", "前端交互", "设计易用的表单、响应式布局和无障碍交互。",
     "优先使用项目已有组件和主题变量。按任务频率排列操作，检查键盘焦点和表单标签。"
     "覆盖空白、加载、失败、禁用和成功状态。核对桌面及窄屏的换行、触控区域、滚动和溢出。交接时列出未实际验证的交互。"),
    ("api-design", "接口设计", "设计兼容的请求、响应和错误处理。",
     "先核对现有客户端和接口契约。明确鉴权范围、必填字段、缺省行为、大小限制及并发更新策略。"
     "为成功、非法输入、未授权和重复提交给出可验证示例。检查敏感数据是否进入响应和日志。"),
    ("testing", "测试用例设计", "根据验收标准设计可复现的测试用例。",
     "按每项已批准要求建立用例，包含前置条件、最小输入、操作步骤、预期结果和可留存证据。"
     "同时考虑正常路径、边界、权限拒绝及失败恢复。区分已运行结果和建议执行的测试，不编造通过记录。"),
    ("review", "代码审查", "审查改动中的缺陷、回归和缺少的测试。",
     "从实际差异和调用方入手，检查正确性、数据完整性、权限和兼容性。"
     "按影响排序，指出文件位置、触发条件、后果和最小修复建议。区分阻塞问题与可选改进。遵守角色要求的输出格式。"),
)


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _validate(name, description, instructions):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w-][\w .-]{0,63}", name)
            or name.endswith((" ", "."))):
        raise UserError("技能名称限 1–64 个字符，可用中英文、数字、空格、点、短横线和下划线。")
    for text, limit in ((description, 500), (instructions, MAX_BODY)):
        if not isinstance(text, str) or not text.strip() or len(text) > limit or "\0" in text:
            raise UserError(f"请填写有效的技能简介（最多 500 字）和正文（最多 {MAX_BODY} 字）。")
    return dict(name=name, description=description, instructions=instructions)


def _parse(raw):
    """Read common SKILL.md scalar fields without evaluating YAML tags or objects."""
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError as exc:
        raise UserError("SKILL.md 必须为 UTF-8 文本。") from exc
    parts = re.split(r"^---[ \t]*$", text, maxsplit=2, flags=re.M)
    if len(parts) != 3 or parts[0].strip():
        raise UserError("SKILL.md 须以 --- 包围的 name 和 description 开头。")
    fields = {}
    lines = parts[1].splitlines()
    for i, line in enumerate(lines):
        match = re.fullmatch(r"(name|description):[ \t]*(.*)", line)
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if key in fields:
            raise UserError("SKILL.md 含重复字段。")
        if value in ("|", ">", "|-", ">-", "|+", ">+", ""):
            block = []
            for extra in lines[i + 1:]:
                if extra and not extra[0].isspace():
                    break
                block.append(extra.strip())
            value = (" " if value.startswith(">") else "\n").join(block).strip()
        elif value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise UserError("SKILL.md 的引号格式无效。") from exc
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        fields[key] = value
    return _validate(fields.get("name"), fields.get("description"), parts[2].strip())


def _safe_path(name):
    parts = name.split("/")
    if (len(name) > 240 or len(parts) > 12 or any(
            not p or p.startswith(".") or p.endswith((".", " ")) or not p.isprintable()
            or re.search(r'[\\:*?"<>|]', p)
            or re.fullmatch(r"(?i)(con|aux|prn|nul|com[1-9]|lpt[1-9])(\..*)?", p)
            or p.casefold() in ("config.local.json", "auth.json", "credentials.json")
            or p.lower().endswith((".key", ".pem", ".p12", ".pfx")) for p in parts)):
        raise UserError("包中包含不安全的路径、隐藏文件或凭据文件。")
    return name


def _decode(value):
    if not isinstance(value, str):
        raise UserError("技能文件编码无效。")
    return base64.b64decode(value, validate=True)


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _unpack(data):
    files, seen = {}, set()
    total = 0

    def put(name, raw):
        nonlocal total
        total += len(raw)
        if len(files) >= MAX_FILES or total > MAX_PACKAGE:
            raise UserError("技能包最多 64 个文件，解压后总大小不超过 1 MiB。")
        if name.casefold() in seen:
            raise UserError("技能包中存在重名文件。")
        seen.add(name.casefold())
        files[_safe_path(name)] = raw

    try:
        if "zip" in data:
            raw = _decode(data["zip"])
            if len(raw) > MAX_PACKAGE + 65536:
                raise UserError("压缩包过大。")
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                if len(archive.infolist()) > MAX_FILES * 2:
                    raise UserError("技能包目录项过多。")
                for item in archive.infolist():
                    _safe_path(item.orig_filename.rstrip("/"))
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    if (mode not in (0, stat.S_IFREG, stat.S_IFDIR) or item.flag_bits & 1
                            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                            or item.file_size > MAX_PACKAGE - total):
                        raise UserError("仅支持普通 ZIP 文件，不能包含链接、加密文件或超限内容。")
                    if not item.is_dir():
                        with archive.open(item) as source:
                            put(item.filename, source.read(MAX_PACKAGE - total + 1))
        elif isinstance(data.get("files"), dict):
            for name, value in data["files"].items():
                put(name, _decode(value))
        else:
            raise UserError("请选择 SKILL.md、技能文件夹或 ZIP。")
    except UserError:
        raise
    except (ValueError, OSError, zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
        raise UserError("技能包损坏或编码无效。") from exc
    roots = [p[:-8] for p in files if p.split("/")[-1] == "SKILL.md"]
    if len(roots) != 1 or any(not p.startswith(roots[0]) for p in files):
        raise UserError("每个包只能包含一份 SKILL.md，其他文件须在其所在目录内。")
    package = {k[len(roots[0]):]: v for k, v in files.items()}
    source = package.pop("SKILL.md")
    if any(p.split("/")[0] not in {"references", "scripts", "assets", "agents"} for p in package):
        raise UserError("附加文件请放在 references、scripts、assets 或 agents 目录内。")
    return dict(_parse(source), files={k: _b64(v) for k, v in package.items()}, original=_b64(source))


def _export(package):
    source = _decode(package["original"]) if package.get("original") else (
        "---\nname: " + json.dumps(package["name"], ensure_ascii=False) +
        "\ndescription: " + json.dumps(package["description"], ensure_ascii=False) +
        "\n---\n\n" + package["instructions"] + "\n").encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", source)
        for name, encoded in package["files"].items():
            archive.writestr(_safe_path(name), _decode(encoded))
    return {"zip": _b64(buffer.getvalue())}


def _entry(key, package, source, history):
    return dict(id=key, name=package["name"], description=package["description"], source=source,
                version=_digest(package), history=history, files=sorted(package["files"]))


def _builtins():
    for key, name, description, instructions in _BUILTINS:
        yield key, dict(_validate(name, description, instructions), files={})


def _index(directory):
    path = Path(directory) / "agent-skills.json"
    try:
        if not path.exists():
            return {k: _entry(k, p, "builtin", []) for k, p in _builtins()}
        items = json.loads(path.read_bytes())
        if not isinstance(items, dict) or any(row["id"] != k or not isinstance(row["history"], list)
                                             for k, row in items.items()):
            raise ValueError()
        return items
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise UserError("技能仓库读取失败，原文件已保留。") from exc


def _store(directory, package):
    path = Path(directory) / "skill-versions" / (_digest(package) + ".json")
    if not path.exists():
        path.parent.mkdir(exist_ok=True, parents=True)
        models._atomic_write(path, json.dumps(package, ensure_ascii=False).encode())


def version(directory, digest):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise UserError("技能版本无效。")
    path = Path(directory) / "skill-versions" / (digest + ".json")
    try:
        if path.exists():
            package = json.loads(path.read_bytes())
            if _digest(package) == digest:
                return package
        else:
            for _, package in _builtins():
                if _digest(package) == digest:
                    return package
    except (OSError, ValueError):
        pass
    raise UserError("引用的技能版本丢失或内容已改变。")


def _users(directory):
    from .agent_flows import catalog
    users = {}
    for role in catalog(directory)["agents"]:
        ids = {s["id"] for s in role.get("skills", [])}
        for ref in role.get("plugins", []):
            from .plugin_library import version as plugin_version
            ids.update(s["id"] for s in plugin_version(directory, ref["version"])["skills"])
        for key in ids:
            users.setdefault(key, []).append(role["name"])
    return users


def catalog(directory):
    rows, users = _index(directory), _users(directory)
    return dict(revision=_digest(rows), skills=[dict(row, used_by=users.get(k, [])) for k, row in rows.items()])


def _current(rows, key):
    if not isinstance(key, str) or key not in rows:
        raise UserError("技能不存在，请重新加载。")
    return rows[key]


def manage(directory, data):
    if not isinstance(data, dict):
        raise UserError("请提供有效的技能操作。")
    action = data.get("action")
    key = data.get("id")
    if action in ("load", "export"):
        item = _current(_index(directory), key)
        package = version(directory, item["version"])
        if action == "export":
            return _export(package)
        return dict(item, instructions=package["instructions"])
    with models._writer(directory):
        rows = _index(directory)
        if data.get("revision") != _digest(rows):
            raise ModelSettingsConflict("技能仓库已有更新，请重新加载。")
        old = _current(rows, key) if key is not None else None
        if action == "delete" and old:
            if old["source"] == "builtin" or key in _users(directory):
                raise UserError("内置技能或仍被角色引用的技能无法删除。")
            del rows[key]
        else:
            source = old["source"] if old else "custom"
            if action == "rollback" and old:
                digest = data.get("version")
                if digest not in old["history"]:
                    raise UserError("没有对应的历史版本。")
                package = version(directory, digest)
            elif action == "import" and not old:
                package = _unpack(data)
                source = "imported"
            elif action == "save":
                base = old or (_current(rows, data["copy_from"]) if data.get("copy_from") else None)
                files = version(directory, base["version"])["files"] if base else {}
                package = dict(_validate(data.get("name"), data.get("description"), data.get("instructions")),
                               files=files)
                if sum(len(_decode(v)) for v in files.values()) + len(package["instructions"].encode()) + \
                        len(package["description"].encode()) + len(package["name"].encode()) + 1024 > MAX_PACKAGE:
                    raise UserError("编辑后的技能包过大。")
            else:
                raise UserError("无效的技能操作。")
            if not old and len(rows) >= 128:
                raise UserError("技能最多 128 个。")
            if any(k != key and row["name"].casefold() == package["name"].casefold() for k, row in rows.items()):
                raise UserError("已有同名技能，请先改名。")
            history = []
            if old:
                _store(directory, version(directory, old["version"]))
                history = list(dict.fromkeys([old["version"], *old["history"]]))[:20]
                history = [v for v in history if v != _digest(package)]
            _store(directory, package)
            key = key or "s-" + uuid.uuid4().hex
            rows[key] = _entry(key, package, source, history)
        # A persisted catalog must also survive future edits to the shipped examples.
        if not (Path(directory) / "agent-skills.json").exists():
            for _, builtin in _builtins():
                _store(directory, builtin)
        models._atomic_write(Path(directory) / "agent-skills.json", json.dumps(rows, ensure_ascii=False).encode())
        return catalog(directory)


def check_preload(size):
    if size > 32000:
        raise UserError("预加载技能正文超过 32000 字，请改为按需加载。")


def bind(directory, mounts, request, *, pin):
    if not mounts:
        return []
    rows = _index(directory)
    bound = []
    for mount in mounts:
        item = _current(rows, mount["id"])
        active = mount["mode"] == "always"
        if mount["mode"] == "manual":
            active = bool(re.search(r"(?<!\S)/" + re.escape(item["name"]) + r"(?=$|[\s,，.。:：!！?？])", request))
        if pin:
            _store(directory, version(directory, item["version"]))
        bound.append(dict(id=item["id"], name=item["name"], description=item["description"],
                          version=item["version"], mode=mount["mode"], active=active))
    return bound
