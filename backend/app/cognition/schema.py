"""认知节点模型：字段默认、规范渲染/解析、块/文件哈希、ID 与 scope 校验。

文件格式（v1，评审 P1-8 定稿）：
- 主题页条目块：``## <id> · <title>`` 开头，随后每行 ``- <key>: <json>``，
  空行后是正文（行首 ``## `` 转义为 ``\\## ``，解析时还原）。
- 单节点文件（method/note/skill_digest）：``---`` 包裹的 ``key: <json>``
  frontmatter + 空行 + 正文。
所有标量/日期都用 JSON 序列化（带引号字符串），解析器用 json.loads 回读，
避免 YAML 日期对象、特殊字符与冒号空格破坏解析。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime
from typing import Any

NODE_TYPES = ("fact", "preference", "experience", "method", "note", "skill_digest")
TYPE_PREFIX = {
    "fact": "fact",
    "preference": "pref",
    "experience": "exp",
    "method": "method",
    "note": "note",
    "skill_digest": "digest",
}
LEVEL_BY_TYPE = {
    "fact": "entry",
    "preference": "entry",
    "experience": "case",
    "method": "principle",
    "note": "entry",
    "skill_digest": "digest",
}
FILE_STATUSES = ("active", "stale", "superseded", "archived")
ALL_STATUSES = ("proposed",) + FILE_STATUSES
PROVENANCES = ("self", "external", "system", "mixed")
ORIGINS = (
    "manual",
    "feedback",
    "review",
    "tool",
    "legacy",
    "agent",
    "codex",
    "claude",
    "hermes",
    "zhiwen",
    "digest",
)

# 正文最大长度（设计稿 §3.4）
CONTENT_LIMITS = {
    "fact": 600,
    "preference": 600,
    "experience": 600,
    "method": 1500,
    "note": 2000,
    # v2 digest 的 content 只存核心原则（≤200 字）；1500 仍兼容存量 v1（实测最长 1118）
    "skill_digest": 1500,
}
TITLE_LIMIT = 80
CONTEXT_LIMIT = 300
NOT_APPLICABLE_LIMIT = 200

_SCOPE_RE = re.compile(r"^(global|project:[A-Za-z0-9_\-]+|task:[A-Za-z0-9_\-]+)$")
_TASK_CLASS_RE = re.compile(r"^task:[a-z0-9][a-z0-9\-]{0,40}$")
_PROJECT_SLUG_RE = re.compile(r"^project:[a-z0-9_][a-z0-9\-_]{0,80}$")
_BLOCK_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,80}$")
_META_LINE_RE = re.compile(r"^- ([a-z][a-z0-9_]*): (.*)$")
_HEADER_RE = re.compile(r"^##\s+([A-Za-z][A-Za-z0-9_-]+)\s+·\s?(.*)$")
_FRONT_RE = re.compile(r"^([a-z][a-z0-9_]*): (.*)$")

_CORE_FIELDS = (
    "id",
    "type",
    "title",
    "scope",
    "scope_note",
    "status",
    "confidence",
    "provenance",
    "origin",
    "level",
    "context",
    "when_to_use",
    "not_applicable",
    "source_refs",
    "created",
    "verified",
    "review_after",
    "stale_reason",
    "links",
    "evidence",
    "verified_in",
    "last_applied",
    "applied_count",
    "dormant",
    "validation",
    "principle_id",
    "skill_name",
    "skill_source",
    "skill_sources",
    "skill_slug",
    "skill_path",
    "skill_content_hash",
    "summary",
    "applicable_when",
    "not_applicable_when",
    "preconditions",
    "steps_digest",
    "cautions",
    "conflicts",
    "digest_version",
    "schema_version",
    "generated_at",
    "generated_by",
)


def scope_parts(scope: str) -> tuple[str, str]:
    """把 scope 拆成 (kind, value)：global→('global','')，project:x→('project','x')。"""
    raw = str(scope or "").strip()
    if raw == "global" or ":" not in raw:
        return ("global" if raw in ("", "global") else raw, "")
    kind, value = raw.split(":", 1)
    return kind, value


def valid_scope(scope: str) -> bool:
    raw = str(scope or "").strip()
    if raw == "global":
        return True
    kind, value = scope_parts(raw)
    if kind == "project":
        return bool(value) and bool(_PROJECT_SLUG_RE.match(raw)) or raw == "project:unspecified"
    if kind == "task":
        return bool(_TASK_CLASS_RE.match(raw))
    return False


def norm_name(name: str) -> str:
    """与 skills/scan._norm_name 一致的名称归一化（用于 digest id/路径）。"""
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _scalar(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, dict):
        return {str(k): _scalar(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scalar(v) for v in value]
    return value


def normalize_date(value: Any) -> str:
    """归一化为 YYYY-MM-DD 字符串；空/非法返回空串。"""
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if not text:
        return ""
    if len(text) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    return ""


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def type_from_id(node_id: str) -> str:
    """按 id 前缀推断节点类型（主题页条目块不单独存 type 字段）。"""
    prefix = str(node_id or "").split("-", 1)[0]
    for node_type, pref in TYPE_PREFIX.items():
        if pref == prefix:
            return node_type
    return "fact"


def make_node_id(node_type: str, seed: str | None = None) -> str:
    prefix = TYPE_PREFIX.get(node_type, "node")
    if seed is None:
        return f"{prefix}-{uuid.uuid4().hex[:8]}"
    return f"{prefix}-{hashlib.sha1(str(seed).encode('utf-8')).hexdigest()[:8]}"


def digest_node_id(origin: str, skill_name: str) -> str:
    """digest id = digest- + sha1(f"{origin}|{norm_name}")[:8]（N1 稳定）。"""
    seed = f"{str(origin or '').strip()}|{norm_name(skill_name)}"
    return "digest-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]


def content_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def file_hash(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    return hashlib.sha256(data).hexdigest()


def block_hash(block_text: str) -> str:
    """块 hash 字节域：规范块文本（strip 首尾空行、LF）的 sha256。"""
    canonical = str(block_text or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(canonical.strip("\n").encode("utf-8")).hexdigest()


def normalize_node(node: dict) -> dict:
    """补默认值、规范类型/日期、固定字段顺序（可重复调用幂等）。"""
    raw = dict(node or {})
    out: dict[str, Any] = {}
    node_type = str(raw.get("type") or "fact").strip()
    out["id"] = str(raw.get("id") or make_node_id(node_type)).strip()
    out["type"] = node_type
    out["title"] = " ".join(str(raw.get("title") or "").split())[:TITLE_LIMIT]
    scope = str(raw.get("scope") or "global").strip()
    # 非法 scope 不做静默降级（旧实现会落成 global 最广可见）；保留原值交 validate_node 拒绝
    out["scope"] = scope or "global"
    out["scope_note"] = str(raw.get("scope_note") or "").strip()[:200]
    status = str(raw.get("status") or "active").strip()
    out["status"] = status
    try:
        conf = float(raw.get("confidence", 0.7))
    except (TypeError, ValueError):
        conf = 0.7
    out["confidence"] = max(0.0, min(1.0, round(conf, 3)))
    out["provenance"] = str(raw.get("provenance") or "self").strip() or "self"
    out["origin"] = str(raw.get("origin") or "manual").strip() or "manual"
    out["level"] = str(raw.get("level") or LEVEL_BY_TYPE.get(node_type, "entry"))
    out["context"] = str(raw.get("context") or "").strip()[:CONTEXT_LIMIT]
    out["when_to_use"] = str(raw.get("when_to_use") or "").strip()[:120]
    out["not_applicable"] = str(raw.get("not_applicable") or "").strip()[:NOT_APPLICABLE_LIMIT]
    out["source_refs"] = [str(x).strip() for x in (raw.get("source_refs") or []) if str(x).strip()]
    out["created"] = normalize_date(raw.get("created")) or today_str()
    out["verified"] = normalize_date(raw.get("verified"))
    out["review_after"] = normalize_date(raw.get("review_after"))
    out["stale_reason"] = str(raw.get("stale_reason") or "").strip()[:80]
    links = raw.get("links") or {}
    if not isinstance(links, dict):
        links = {}
    norm_links: dict[str, Any] = {}
    sources = [str(x).strip() for x in (links.get("sources") or []) if str(x).strip()]
    related = []
    for item in links.get("related") or []:
        if isinstance(item, dict) and item.get("id"):
            entry = {"id": str(item.get("id")).strip()}
            if item.get("reason"):
                entry["reason"] = str(item.get("reason"))[:160]
            related.append(entry)
        elif isinstance(item, str) and item.strip():
            related.append({"id": item.strip()})
    supersedes = [str(x).strip() for x in (links.get("supersedes") or []) if str(x).strip()]
    if sources:
        norm_links["sources"] = list(dict.fromkeys(sources))
    if related:
        norm_links["related"] = related[:10]
    if supersedes:
        norm_links["supersedes"] = list(dict.fromkeys(supersedes))
    if links.get("superseded_by"):
        norm_links["superseded_by"] = str(links.get("superseded_by")).strip()
    if links.get("principle_id"):
        norm_links["principle_id"] = str(links.get("principle_id")).strip()
    out["links"] = norm_links
    evidence = raw.get("evidence") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    ev_supports = [
        _evidence_item(x) for x in (evidence.get("supports") or []) if _evidence_item(x)
    ]
    ev_contradicts = [
        _evidence_item(x) for x in (evidence.get("contradicts") or []) if _evidence_item(x)
    ]
    out["evidence"] = {}
    if ev_supports:
        out["evidence"]["supports"] = _dedupe_evidence(ev_supports)
    if ev_contradicts:
        out["evidence"]["contradicts"] = _dedupe_evidence(ev_contradicts)
    verified_in = []
    for item in raw.get("verified_in") or []:
        if isinstance(item, dict) and item.get("scope"):
            verified_in.append(
                {
                    "scope": str(item.get("scope")).strip(),
                    "run_id": item.get("run_id"),
                    "date": normalize_date(item.get("date")),
                    "record_id": item.get("record_id"),
                }
            )
        elif isinstance(item, str) and item.strip():
            verified_in.append({"scope": item.strip()})
    out["verified_in"] = verified_in
    out["last_applied"] = normalize_date(raw.get("last_applied"))
    try:
        out["applied_count"] = max(0, int(raw.get("applied_count") or 0))
    except (TypeError, ValueError):
        out["applied_count"] = 0
    out["dormant"] = bool(raw.get("dormant", False))
    out["validation"] = str(raw.get("validation") or "").strip()
    out["principle_id"] = str(raw.get("principle_id") or "").strip() or None
    for key in (
        "skill_name",
        "skill_source",
        "skill_slug",
        "skill_path",
        "skill_content_hash",
        "summary",
        "applicable_when",
        "not_applicable_when",
        "preconditions",
        "cautions",
        "conflicts",
        "generated_at",
        "generated_by",
    ):
        value = raw.get(key)
        out[key] = str(value).strip() if value not in (None, "") else ""
    skill_sources = [
        str(x).strip() for x in (raw.get("skill_sources") or []) if str(x).strip()
    ]
    out["skill_sources"] = list(dict.fromkeys(skill_sources))
    steps = raw.get("steps_digest") or []
    if isinstance(steps, str):
        steps = [steps]
    out["steps_digest"] = [str(s).strip() for s in steps if str(s).strip()][:10]
    try:
        out["digest_version"] = int(raw.get("digest_version") or 0)
    except (TypeError, ValueError):
        out["digest_version"] = 0
    if node_type == "skill_digest":
        # schema_version：digest 节点格式版本（缺省 1 = 旧 content 拼接格式；2 = 结构化字段为唯一来源）
        try:
            schema_version = int(raw.get("schema_version") or 1)
        except (TypeError, ValueError):
            schema_version = 1
        out["schema_version"] = max(1, schema_version)
    out["content"] = str(raw.get("content") or "").strip()
    # 其它未知字段保留（不写入 canonical 输出，避免元数据漂移）
    return out


def _evidence_item(item: Any) -> str:
    if isinstance(item, dict):
        value = item.get("id") or item.get("run_id")
        return str(value or "").strip()
    return str(item or "").strip()


def _dedupe_evidence(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _extra_fields(node: dict) -> dict[str, Any]:
    # 核心字段由 _meta_lines()/canonical_node_file() 先写；这里必须全部排除，
    # 否则 skill_digest 等带扩展字段的节点会在 frontmatter 里重复输出同名键
    skip = set(_CORE_FIELDS) | {"id", "type", "title", "content"}
    out = {}
    for key, value in node.items():
        if key in skip or key.startswith("_"):
            continue
        if value in (None, "", [], {}, False, 0) and key not in ("digest_version",):
            continue
        out[key] = _scalar(value)
    return out


def _meta_lines(node: dict) -> list[str]:
    lines: list[str] = []
    for key in _CORE_FIELDS:
        if key in ("id", "type", "title", "content"):
            continue
        value = _scalar(node.get(key))
        if value in (None, "", [], {}, False, 0) and key not in ("confidence", "level", "status", "scope", "provenance", "origin", "created"):
            continue
        lines.append(f"- {key}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    for key, value in _extra_fields(node).items():
        lines.append(f"- {key}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    return lines


def _escape_body(body: str) -> str:
    lines = []
    for line in str(body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith("## "):
            line = "\\" + line
        lines.append(line)
    return "\n".join(lines).strip("\n")


def _unescape_body(body: str) -> str:
    lines = []
    for line in str(body or "").split("\n"):
        if line.startswith("\\## "):
            line = line[1:]
        lines.append(line)
    return "\n".join(lines).strip("\n")


def canonical_block(node: dict) -> str:
    """规范条目块文本（带末尾换行）；同节点两次渲染字节一致。"""
    item = normalize_node(node)
    title = " ".join(str(item["title"]).split())
    head = f"## {item['id']} · {title}"
    body = _escape_body(item.get("content") or "")
    parts = [head, *_meta_lines(item)]
    if body:
        parts.append("")
        parts.append(body)
    return "\n".join(parts)


def canonical_node_file(node: dict) -> str:
    """规范单节点文件文本（frontmatter + 正文，末尾换行）。"""
    item = normalize_node(node)
    lines = ["---", f"id: {json.dumps(item['id'], ensure_ascii=False)}"]
    lines.append(f"type: {json.dumps(item['type'], ensure_ascii=False)}")
    lines.append(f"title: {json.dumps(item['title'], ensure_ascii=False)}")
    for key in _CORE_FIELDS:
        if key in ("id", "type", "title", "content"):
            continue
        value = _scalar(item.get(key))
        if value in (None, "", [], {}, False, 0) and key not in ("confidence", "level", "status", "scope", "provenance", "origin", "created"):
            continue
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    for key, value in _extra_fields(item).items():
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    lines.append("---")
    body = str(item.get("content") or "").strip("\n")
    text = "\n".join(lines) + "\n"
    if body:
        text += "\n" + body + "\n"
    return text


def _parse_value(raw: str) -> Any:
    text = str(raw).strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text.strip().strip('"').strip("'")


def _validate_parsed(node: dict, errors: list[str], where: str) -> None:
    nid = str(node.get("id") or "")
    if not _BLOCK_ID_RE.match(nid):
        errors.append(f"{where}: 非法节点 id {nid!r}")
    ntype = str(node.get("type") or "")
    if ntype not in NODE_TYPES:
        errors.append(f"{where}: 未知节点类型 {ntype!r}")
    scope = str(node.get("scope") or "")
    if not valid_scope(scope):
        errors.append(f"{where}: 非法 scope {scope!r}")
    status = str(node.get("status") or "")
    if status == "proposed":
        errors.append(f"{where}: 文件不允许 status=proposed（proposed 只存在于 learning_actions）")
    elif status not in FILE_STATUSES:
        errors.append(f"{where}: 非法状态 {status!r}")


def parse_blocks(text: str) -> tuple[list[dict], list[str]]:
    """解析主题页里的条目块；返回 (nodes, errors)。坏块跳过不崩溃。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = clean.split("\n")
    nodes: list[dict] = []
    errors: list[str] = []
    current: dict | None = None
    body_lines: list[str] = []
    in_body = False

    def _flush():
        nonlocal current, body_lines, in_body
        if current is None:
            return
        if not current.get("type"):
            current["type"] = type_from_id(str(current.get("id") or ""))
        current["content"] = _unescape_body("\n".join(body_lines).strip("\n"))
        _validate_parsed(current, errors, f"块 {current.get('id') or '?'}")
        nodes.append(current)
        current = None
        body_lines = []
        in_body = False

    for line in lines:
        header = _HEADER_RE.match(line)
        if header:
            _flush()
            raw_title = header.group(2).strip()
            current = {"id": header.group(1), "title": raw_title}
            body_lines = []
            in_body = False
            continue
        if current is None:
            continue
        if not in_body:
            meta = _META_LINE_RE.match(line)
            if meta:
                key = meta.group(1)
                if key in ("id", "title"):
                    current[key] = str(_parse_value(meta.group(2)))
                else:
                    current[key] = _parse_value(meta.group(2))
                continue
            if not line.strip():
                in_body = True
                continue
            # 非元数据行直接视为正文（兼容人工手写）
            in_body = True
            body_lines.append(line)
        else:
            body_lines.append(line)
    _flush()
    return nodes, errors


def parse_node_file(text: str) -> tuple[dict | None, str | None]:
    """解析单节点文件（frontmatter + 正文）；返回 (node, error)。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = clean.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, "缺少 frontmatter 起始 ---"
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return None, "缺少 frontmatter 结束 ---"
    node: dict[str, Any] = {}
    errors: list[str] = []
    for line in lines[1:end]:
        if not line.strip():
            continue
        match = _FRONT_RE.match(line)
        if not match:
            errors.append(f"无法解析行：{line[:60]}")
            continue
        node[match.group(1)] = _parse_value(match.group(2))
    body = "\n".join(lines[end + 1 :]).strip("\n")
    if body:
        node["content"] = body
    if not node.get("id"):
        return None, "缺少 id"
    _validate_parsed(node, errors, f"文件 {node.get('id')}")
    if errors:
        return None, "；".join(errors)
    return normalize_node(node), None


def parse_raw_blocks(text: str) -> list[tuple[str, str]]:
    """按原始文本切出每个条目块（返回 [(id, raw_block_text)]，供块级 hash 定位）。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = clean.split("\n")
    chunks: list[tuple[str, str]] = []
    current_id: str | None = None
    buf: list[str] = []
    for line in lines:
        header = _HEADER_RE.match(line)
        if header:
            if current_id is not None:
                chunks.append((current_id, "\n".join(buf).strip("\n")))
            current_id = header.group(1)
            buf = [line]
        elif current_id is not None:
            buf.append(line)
    if current_id is not None:
        chunks.append((current_id, "\n".join(buf).strip("\n")))
    return chunks


def parse_raw_blocks_with_offsets(text: str) -> list[tuple[str, int, int, str]]:
    """原始条目块 + 在文件中的起止字符偏移（替换块用，保留相邻块字节）。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    matches = list(re.finditer(r"(?m)^##\s+([A-Za-z][A-Za-z0-9_-]+)\s+·\s?.*$", clean))
    out: list[tuple[str, int, int, str]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(clean)
        raw = clean[start:end].strip("\n")
        out.append((match.group(1), start, end, raw))
    return out
