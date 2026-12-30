"""Agent 工具辅助纯函数：XML 工具调用解析、标记清洗、结果瘦身、历史重建、缓存键、前缀哈希、写后验证（自 langgraph_agent.py 拆分）。"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from ..runtime_config import effective
from .user_images import (
    KB_VISION_PATHS_KEY,
    build_multimodal_question,
    parse_kb_vision_marker,
    user_image_refs_from_tool_trace,
)

logger = logging.getLogger(__name__)
# ==== 函数体（原文）====
def _parse_xml_tool_calls(text: str) -> list[dict]:
    """解析 XML 风格工具调用文本（deepseek 等模型的兜底格式）。

    支持两种常见形态：
      <tool_calls><invoke name="bash"><parameter name="command">ls</parameter></invoke></tool_calls>
      <tool_use name="bash"><parameter name="command">ls</parameter></tool_use>
    返回 langchain AIMessage.tool_calls 格式的列表，解析失败返回空列表。
    """
    import re as _re

    text = _normalize_tool_markers(text)
    calls: list[dict] = []
    # 匹配 <invoke name="X"> / <tool_use name='X'> / <tool_call> / <function> /
    # <antml:invoke> 等（容忍 name= 两侧空格与单双引号）
    pattern = _re.compile(
        r"<(?:invoke|tool_use|tool_call|function|tool|antml:invoke)\s+name\s*=\s*[\"']([^\"']+)[\"'][^>]*>"
        r"(.*?)</(?:invoke|tool_use|tool_call|function|tool|antml:invoke)>",
        _re.S | _re.I,
    )
    for m in pattern.finditer(text):
        name = m.group(1).strip()
        body = m.group(2)
        if not name:
            continue
        args: dict = {}
        # 参数：<parameter name="k">v</parameter>
        for pm in _re.finditer(
            r"<parameter\s+name\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</parameter>",
            body,
            _re.S,
        ):
            k = pm.group(1).strip()
            v = pm.group(2).strip()
            if not k or not v:
                continue
            # 参数值统一尝试 JSON 解析（数字/布尔/数组/对象），失败按字符串；
            # 解析出 null 时跳过该参数（由 _mcp_default_args 补默认值，
            # 避免把 null 传给服务端触发 "expected X, received null"）
            try:
                parsed = json.loads(v)
                if parsed is not None:
                    args[k] = parsed
            except Exception:
                args[k] = v
        # 参数：JSON 内嵌（<arguments>{...}</arguments> 或裸 JSON）
        if not args:
            for am in _re.finditer(
                r"<arguments[^>]*>(.*?)</arguments>", body, _re.S
            ):
                raw = am.group(1).strip()
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        args = parsed
                except Exception:
                    pass
        if not args:
            # 裸 JSON 兜底（body 本身就是 JSON）
            try:
                parsed = json.loads(body.strip())
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                pass
        calls.append(
            {
                "name": name,
                "args": args,
                "id": f"xml_{len(calls)}",
                "type": "tool_call",
            }
        )
    return calls


def _q(p) -> str:
    """拼进 shell 命令的路径：正斜杠 + 双引号。

    Windows 命令经 Git Bash 执行（见 tools_extra._bash_argv），反斜杠会被
    bash 当转义符吃掉——`D:\\conda_envs\\py.exe` 变成 `D:conda_envspy.exe`，
    直接 command not found(127)。正斜杠两种 shell 都认。
    """
    return '"' + str(p).replace("\\", "/") + '"'


def _verify_python(settings) -> str:
    """验证用 Python 解释器：按 shell 后端翻译路径；docker 内用 python。"""
    from ..tools_extra import shell_python

    sandbox = str(effective(settings, "command_sandbox") or "subprocess").strip().lower()
    if sandbox == "docker":
        return "python"
    return shell_python(settings)


def _verify_target(settings, path: str) -> str:
    """验证目标路径：按 shell 后端把 Windows 盘符路径翻译成 shell 可见路径。"""
    from ..tools_extra import detect_bash_backend, shell_path

    sandbox = str(effective(settings, "command_sandbox") or "subprocess").strip().lower()
    if sandbox == "docker":
        return path
    backend = detect_bash_backend(settings).get("backend", "")
    return shell_path(path, backend)


def _pick_verify_command(settings, path: str) -> str | None:
    """为单个写入/编辑的文件选择验证命令。

    优先级：显式配置的 verify_command（全局）> 按扩展名自动检测。
    自动检测覆盖：.py（py_compile）/ .js/.mjs/.cjs（node --check）/
    .json / .yaml/.yml（语法解析），其余类型不验证。
    """
    explicit = str(effective(settings, "verify_command") or "").strip()
    if explicit:
        return explicit
    # 注意：effective(key) 不传 default，否则永远返回 default 读不到 settings 属性
    if not effective(settings, "verify_auto_detect"):
        return None
    py = _verify_python(settings)
    target = _verify_target(settings, path)
    ext = Path(path).suffix.lower()
    if ext == ".py":
        return f"{_q(py)} -m py_compile {_q(target)}"
    if ext in (".js", ".mjs", ".cjs"):
        return f"node --check {_q(target)}"
    if ext == ".json":
        # python -m json.tool：语法错误时非零退出，输出原样捕获，避免嵌套引号
        return f"{_q(py)} -m json.tool {_q(target)}"
    if ext in (".yaml", ".yml"):
        return (
            f"{_q(py)} -c "
            f"\"import yaml,sys; yaml.safe_load(open(sys.argv[1], encoding='utf-8'))\" "
            f"{_q(target)}"
        )
    return None


# 验证解释器可用性探测（按 shell 后端缓存）：解释器不存在是环境问题，
# 不是文件错误——不能计 verify_fail 或让模型反复重写同一文件。
_VERIFY_PROBE_CACHE: dict[tuple[str, str, str], tuple[bool, str]] = {}


def _verify_env_ok(settings, run_command) -> tuple[bool, str]:
    py = _verify_python(settings)
    sandbox = str(effective(settings, "command_sandbox") or "subprocess").strip().lower()
    key = (py, sandbox, str(getattr(settings, "command_shell", "auto")))
    if key in _VERIFY_PROBE_CACHE:
        return _VERIFY_PROBE_CACHE[key]
    result = run_command(settings, f"{_q(py)} -c \"print('verify-ok')\"")
    ok = int(result.get("exit_code") or 0) == 0 and not result.get("error")
    detail = str(result.get("output") or result.get("error") or "")[:300]
    _VERIFY_PROBE_CACHE[key] = (ok, detail)
    return ok, detail


def _run_verify(
    settings, paths: list[str], project_dir: str | None = None
) -> list[dict]:
    """对写入/编辑的文件逐条运行验证，返回 [{path, command, exit_code, output}]。"""
    from ..tools_extra import _resolve_workspace, _run_command

    sandbox = str(effective(settings, "command_sandbox") or "subprocess").strip().lower()
    workspace = Path(_resolve_workspace(settings, project_dir)).resolve()

    def _verifiable_path(path: str) -> str:
        # Docker 沙箱里没有宿主机盘符路径：工作目录内的文件映射到 /workspace
        if sandbox != "docker":
            return path
        try:
            rel = Path(path).resolve().relative_to(workspace)
            return "/workspace/" + rel.as_posix()
        except ValueError:
            return path

    # 自动检测的验证依赖 Python 解释器：先探活一次。解释器不可用是环境问题，
    # 直接返回 environment_error，由 tools 节点跳过而不是提示模型"修文件"。
    explicit = str(effective(settings, "verify_command") or "").strip()
    needs_python = any(
        Path(p).suffix.lower() in (".py", ".json", ".yaml", ".yml") for p in paths
    )
    if not explicit and needs_python:
        ok, detail = _verify_env_ok(settings, _run_command)
        if not ok:
            py = _verify_python(settings)
            return [
                {
                    "path": p,
                    "command": f"{_q(py)} ...",
                    "exit_code": -1,
                    "error": f"验证环境不可用：{detail or py}",
                    "output": detail,
                    "environment_error": True,
                }
                for p in paths
            ]

    results: list[dict] = []
    for p in paths:
        target = _verifiable_path(p)
        cmd = _pick_verify_command(settings, target)
        if not cmd:
            continue
        try:
            r = (
                _run_command(settings, cmd, project_dir=project_dir)
                if project_dir
                else _run_command(settings, cmd)
            )
            results.append(
                {
                    "path": p,
                    "command": cmd,
                    "exit_code": r.get("exit_code"),
                    "error": r.get("error"),
                    "output": str(r.get("output") or "")[:400],
                }
            )
        except Exception as exc:
            logger.warning("验证命令执行失败 %s：%s", cmd, exc)
            results.append(
                {"path": p, "command": cmd, "exit_code": -1, "error": str(exc), "output": ""}
            )
    return results


# 纯查询类工具：per-run 结果缓存（同轮重复调用直接命中，不重复执行）
# 副作用类（写/改/删/命令/建索引）绝不缓存，否则会掩盖真实状态变化
_CACHEABLE_TOOLS = frozenset(
    {
        "knowledge_base_search",
        "kb_catalog",
        "web_search",
        "list_dir",
        "read_file",
        "grep_search",
        "skill_view",
    }
)


def _tool_cache_key(name: str, args: dict | None) -> str | None:
    """工具结果缓存键：工具名 + 规范化参数序列化（键序无关）。

    返回 None 表示无法序列化（此时不缓存，直接执行）。
    """
    try:
        return name + "|" + json.dumps(
            args or {}, sort_keys=True, ensure_ascii=False
        )
    except Exception:
        return None


# 工具调用 XML 标签：正文中出现说明模型把工具调用写进了回答文本
# （sensenova 等模型偶尔如此），对用户展示前清理，避免 <tool_calls> 泄漏
_XML_TOOL_TAG_RE = re.compile(
    r"</?(?:tool_calls|tool_call|invoke|tool_use|function_calls|function|arguments|parameter)[^>]*>",
    re.I,
)

# 完整工具调用块（含内部参数值）：整体删除，避免仅删标签后参数内容泄漏。
# 覆盖 <tool_calls>…</tool_calls>、<invoke name=…>…</invoke>、
# <tool_use>…</tool_use>、<tool_call>…</tool_call>、<function>…</function>，
# 以及完整的 <parameter>…</parameter>/<arguments>…</arguments> 子元素
# （外层标签未闭合时子元素仍可能完整，逐元素删除防内容残留）。
_XML_TOOL_BLOCK_RE = re.compile(
    r"<(?:tool_calls|tool_call|tool_use|invoke|function|function_calls|parameter|arguments)\b[^>]*>.*?"
    r"</(?:tool_calls|tool_call|tool_use|invoke|function|function_calls|parameter|arguments)>",
    re.S | re.I,
)

# 工具轮检测标记：模型输出这些片段即视为 XML 风格工具调用（含变体）
_XML_TOOL_MARKERS = (
    "<tool_calls",
    "<invoke",
    "<tool_use",
    "<function_calls",
    "<user|tool_calls",
    "<|tool_calls",
    "<|DSML|tool_calls",
    "<function name=",
)


def _normalize_tool_markers(text: str) -> str:
    """归一化工具调用标记的变体写法（全角符号 / |DSML| 前缀等）。

    实测泄漏消息里的标签是全角竖线变体 <｜DSML｜tool_calls>（U+FF5C），
    不归一化则检测/解析/清理全部漏判，正文直接泄漏进最终回答；
    <|DSML|tool_calls>、<|user|tool_calls> 等前缀格式同样先转标准标签。
    """
    if not text:
        return text
    # 全角变体（｜＜＞ = U+FF5C/U+FF1C/U+FF1E）先转 ASCII
    text = text.replace("｜", "|").replace("＜", "<").replace("＞", ">")
    # 去掉 |DSML| / |user| 前缀（竖线数量不限），如
    # <|DSML|tool_calls> / <||DSML||tool_calls> / <|user|tool_calls> → <tool_calls>
    text = re.sub(r"<(/?)(?:\|+DSML\|+|\|+user\|+)", r"<\1", text)
    return text


def _strip_xml_tool_tags(text: str) -> str:
    """清理回答正文中的工具调用 XML 标记（仅影响展示，不改历史消息）。

    整块删除工具调用 XML（含内部参数值），避免只删标签后参数内容（如命令、
    query）泄漏进回答；未闭合/跨片残留的孤立标签再逐个清掉。
    不做 strip：流式分片逐片调用时保持空白原样，拼接不受影响；
    完整文本的收尾清理（strip）在 finalize 做。
    """
    if not text:
        return text
    # 全角/DSML 前缀等变体先归一成标准标签，再走整块删除
    cleaned = _normalize_tool_markers(text)
    # <user|tool_calls> / <|tool_calls> 变体（开/闭标签）：先归一成 <tool_calls>
    cleaned = re.sub(r"</?user\|", "<", cleaned)
    cleaned = re.sub(r"</\|tool_calls", "</tool_calls", cleaned)
    cleaned = re.sub(r"<\|tool_calls", "<tool_calls", cleaned)
    # 整块删除（含内部参数值）
    cleaned = _XML_TOOL_BLOCK_RE.sub("", cleaned)
    # 残留的孤立标签（未闭合/不完整）逐个清掉
    cleaned = _XML_TOOL_TAG_RE.sub("", cleaned)
    return cleaned


# 工具结果进历史前的单字段截断阈值（None = 不截断）。长文档/代码片段需要
# 保留更多上下文；技能全文必须完整（后续轮次照着步骤执行）。
_TOOL_CONTENT_LIMITS: dict[str, int | None] = {
    "skill_view": None,
    "read_file": 6000,
    "knowledge_base_search": 6000,
    # 抓取网页正文：长文由 prepare 落盘 + read_file 分段读，历史只留 6000 预览
    "web_fetch": 6000,
    # 用户回答是后续轮次的分支依据：4 题 ×（题干+选项+自定义回答）
    # 最坏可到 ~5.6k，默认 2500 会把答案截掉。
    "ask_user_question": 6000,
    # 认知库按需读取：单次 8000 字（与 tools/memory.py MAX_CHARS 一致），
    # 进历史不二次腰斩（P1-5/D15）
    "memory_read": 8000,
}
_DEFAULT_CONTENT_LIMIT = 2500


def tool_content_limit(name: str) -> int | None:
    return _TOOL_CONTENT_LIMITS.get(name, _DEFAULT_CONTENT_LIMIT)


def _slim_tool_result(
    result: dict,
    content_limit: int | None = 2500,
    persist_hint: str = "",
) -> dict:
    """工具结果进历史前瘦身：大 content 字段保留首尾、中间省略。

    借鉴 Hermes 的 proactive_prune 思路：模型在本轮已看过完整输出，
    历史里只需要 summary + 关键片段供下一轮决策；小输出原样保留，
    不破坏 provider 已建立的缓存前缀。返回新 dict，不改原 result。

    content_limit=None 表示不截断字符串内容（技能全文必须完整留在历史里，
    否则后续轮次拿不到步骤，skill_view 的改造就失去意义）。
    persist_hint 非空表示完整输出已落盘（tool_output.persist_tool_output），
    截断标记里改给 read_file 路径而不是让模型重新调用工具。
    """

    if not isinstance(result, dict):
        return result
    slim = dict(result)
    # 写后回读块单独限长：它可能包含 payment_history 等结构化字段，
    # 先压缩再进入历史，避免把 2500 字符预算吃光。
    verified = slim.get("_verified")
    if isinstance(verified, dict):
        try:
            from .tool_verification import compact_verified

            slim["_verified"] = compact_verified(verified, 900)
        except Exception:
            pass
    for key in ("content", "output", "entries", "matches"):
        val = slim.get(key)
        if (
            content_limit is not None
            and isinstance(val, str)
            and len(val) > content_limit
        ):
            head = val[: int(content_limit * 0.6)]
            tail = val[-int(content_limit * 0.3) :]
            omitted = len(val) - len(head) - len(tail)
            if persist_hint:
                omission_marker = (
                    f"\n…（中间省略 {omitted} 字符，共 {len(val)} 字符；"
                    f"完整输出已保存到 {persist_hint}，可用 read_file 分段读取）…\n"
                )
            else:
                omission_marker = (
                    f"\n…（中间省略 {omitted} 字符，"
                    f"共 {len(val)} 字符，如需完整内容请重新调用工具）…\n"
                )
            slim[key] = f"{head}{omission_marker}{tail}"
        elif isinstance(val, list) and len(val) > 60:
            # 超长列表（目录/匹配项）只保留前 60 条 + 计数
            slim[key] = val[:60] + [
                {"_omitted": f"… 共 {len(val)} 项，仅显示前 60 项"}
            ]
    return slim


def _tool_detail(result: dict, limit: int = 3500) -> str:
    """生成工具完整输出的展示文本（供 CLI /output 与 Web 工具卡展开查看）。

    只影响展示层：模型历史仍走 _slim_tool_result 的瘦身路径。
    优先取信息量最大的字段（error/output/content/diff/matches/entries），
    都没有时序列化整个结果。
    """
    if not isinstance(result, dict):
        return str(result)[:limit]
    for key in ("error", "output", "content", "diff", "matches", "entries", "result"):
        val = result.get(key)
        if val in (None, "", []):
            continue
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        text = text[:limit]
        if len(val if isinstance(val, str) else "") > limit:
            text += f"\n…（共 {len(str(val))} 字符，已截断）"
        return text
    try:
        return json.dumps(result, ensure_ascii=False)[:limit]
    except Exception:
        return str(result)[:limit]


def _tool_definition_parts(tools, *, sort: bool = False) -> list[str]:
    """工具定义的规范化片段列表（名称+描述+schema）。

    bind_tools 发给模型的正是这三样，构成缓存前缀的一部分：**顺序**、内容
    任何变化都会让 provider 自动前缀缓存整体失效（实测命中率 90% → 29%）。
    默认按实际发送顺序（`sort=False`）：缓存命中看的就是顺序敏感的口径；
    体积统计与语义比对传 `sort=True`（与顺序无关）。
    """
    import json as _json

    items = (
        sorted(tools, key=lambda x: getattr(x, "name", "") or "")
        if sort
        else list(tools)
    )
    parts: list[str] = []
    for t in items:
        name = getattr(t, "name", "") or ""
        desc = getattr(t, "description", "") or ""
        schema = ""
        args_schema = getattr(t, "args_schema", None)
        if args_schema is not None:
            try:
                schema = _json.dumps(
                    args_schema.model_json_schema(),
                    sort_keys=True,
                    ensure_ascii=False,
                )
            except Exception:
                schema = str(args_schema)
        parts.append(f"{name}\u0000{desc}\u0000{schema}")
    return parts


def _tools_prefix_hash(tools) -> str:
    """工具定义的顺序敏感哈希（供缓存前缀监测：顺序变化 = 缓存前缀变化）。"""
    import hashlib as _hashlib

    return _hashlib.md5(
        "\n".join(_tool_definition_parts(tools)).encode("utf-8")
    ).hexdigest()[:12]


def canonical_tools_hash(tools) -> str:
    """工具定义的语义哈希（按名称排序，忽略顺序）：比较工具集合是否等价。"""
    import hashlib as _hashlib

    return _hashlib.md5(
        "\n".join(_tool_definition_parts(tools, sort=True)).encode("utf-8")
    ).hexdigest()[:12]


def _tools_prefix_size(tools) -> int:
    """工具面体积（字符数）：名称+描述+schema（与顺序无关）。

    这是每次 LLM 调用都要带的 payload，也是缓存命中时仍在计费的输入部分；
    把它记进运行记录（tools_chars）并用测试设预算，才能验收"工具瘦身"
    且防止日后无意识膨胀。
    """
    return len("\n".join(_tool_definition_parts(tools, sort=True)))


def _tools_breakdown(tools) -> dict:
    """工具面分项统计：MCP 工具（mcp_ 前缀）与核心工具分开计价。

    生产环境 MCP 往往是工具面的主要来源（实测 104 个 MCP 工具约 10 万
    字符），只看 tools_chars 难以定位；分项能直接指出是谁把体积撑大。
    """
    mcp = [t for t in tools if str(getattr(t, "name", "")).startswith("mcp_")]
    core = [t for t in tools if not str(getattr(t, "name", "")).startswith("mcp_")]
    return {
        "count": len(tools),
        "chars": _tools_prefix_size(tools),
        "core_count": len(core),
        "core_chars": _tools_prefix_size(core),
        "mcp_count": len(mcp),
        "mcp_chars": _tools_prefix_size(mcp),
    }


def _window_has_same(rows: list[dict], content: str, role: str = "system") -> bool:
    """发送窗口内是否已有逐字相同的消息（D 块"变化才追加"的判据）。

    D 块每轮重新渲染，重复注入相同内容只会制造上下文副本、并让该段
    前缀必然 miss；窗口内已有一份时跳过注入，链仍是纯追加形态。
    """
    if not content:
        return True
    for row in rows or []:
        if row.get("role") == role and str(row.get("content") or "") == content:
            return True
    return False


# D 块识别前缀：键 → 该块固定开头文案（与 prepare.py 的注入文案、prompts.py
# 保持一致；新增一种 D 块必须在此登记，否则无法按"最后一条"判定）。
_DBLOCK_PREFIXES: dict[str, str] = {
    "static_dynamic": "# 知识库文档清单",
    "project_memory": "项目记忆（AGENTS.md）：",
    "todos": "# 当前任务清单",
    "trajectory": "最近任务过程摘要：",
    "summary": "以下是对本会话早期内容的摘要",
    "cognition_root": "认知索引（历史信息",
    "cognition_methods": "方法论索引（L0",
    "mcp_hint": "MCP 服务器使用提示",
    "handoff": "会话交接（handoff_task",
    "process_events": "会话进程通知",
    "vision": "用户上传了图片。",
    "attachments": "用户随本轮消息上传了文件附件。",
    "time": "当前时间：",
    "plan_mode": "# 计划模式（只读探索与方案提交）",
}


def _dblock_copies_in_window(
    rows: list[dict] | None, key: str, role: str = "system"
) -> int:
    """统计发送窗口内已有多少条属于该 D 块键的消息（按固定内容前缀识别）。

    仅用于遥测（cognition_stats.copies_in_window），不再作为注入上限——
    上限会让最新状态（如进程通知）在长会话里被静默饿死。
    """
    prefix = _DBLOCK_PREFIXES.get(key)
    if not prefix:
        return 0
    count = 0
    for row in rows or []:
        if row.get("role") == role and str(row.get("content") or "").startswith(prefix):
            count += 1
    return count


def _dblock_last_row(
    rows: list[dict] | None, key: str, role: str = "system"
) -> dict | None:
    """发送窗口内该 D 块键最后一条消息（按固定前缀反向扫描）。"""
    prefix = _DBLOCK_PREFIXES.get(key)
    if not prefix:
        return None
    for row in reversed(rows or []):
        if row.get("role") == role and str(row.get("content") or "").startswith(prefix):
            return row
    return None


def _dblock_version(content: str) -> str:
    """D 块内容版本号（sha1 前 12 位）。

    只用于日志诊断，**不进消息内容**——D 块字节保持不变，前缀缓存不变量
    不受影响（对比：在消息里写版本标记会改变前缀字节，等于主动断一次缓存）。
    """
    import hashlib as _hashlib

    return _hashlib.sha1(str(content or "").encode("utf-8")).hexdigest()[:12]


def _dblock_needs_injection(
    key: str,
    content: str,
    rows: list[dict] | None,
    role: str = "system",
) -> bool:
    """D 块是否需要追加（无状态判据；纯函数，便于单测）。

    从窗口反向找该键**最后一条**已注入的 system 行（按 `_DBLOCK_PREFIXES`
    固定前缀识别）：内容与当前一致 → 跳过（维持纯追加链，不制造副本）；
    不同或不存在 → 追加到链尾。A→B→A 状态回退时窗口最后一条是 B ≠ A，
    因此会重新注入当前 A，模型看到的最新状态始终正确；压缩/时间线回滚把
    旧行踢出窗口后自动补注入。不依赖任何跨轮账本（账本丢失/重置不会再导致
    漏注入或每轮重复注入）。
    """
    if not content:
        return False
    if key not in _DBLOCK_PREFIXES:
        # 未登记前缀的键退回"窗口内有无逐字相同消息"的保守判据
        return not _window_has_same(rows or [], content, role)
    last = _dblock_last_row(rows, key, role)
    if last is None:
        return True
    return str(last.get("content") or "") != content


def _chain_fingerprints(messages: list) -> list[str]:
    """逐条消息的稳定指纹（缓存前缀分歧定位用）。

    纯追加链要求"下一轮请求 = 上一轮实际发送 + 新增"，因此逐条指纹序列
    做前缀比对即可定位"第几条消息起断了"；只做诊断，不参与请求内容。
    """
    import hashlib as _hashlib
    import json as _json

    prints: list[str] = []
    for m in messages:
        content = getattr(m, "content", "")
        if not isinstance(content, str):
            try:
                content = _json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
            except Exception:
                content = str(content)
        extra = getattr(m, "additional_kwargs", None) or {}
        payload = _json.dumps(
            {
                "type": getattr(m, "type", "") or type(m).__name__,
                "content": content,
                "tool_calls": getattr(m, "tool_calls", None) or None,
                "tool_call_id": getattr(m, "tool_call_id", None),
                "name": getattr(m, "name", None),
                "reasoning": extra.get("reasoning_content"),
                # Anthropic 格式思考块（含 signature）：丢失同样会断前缀缓存/触发 400
                "thinking": extra.get("anthropic_thinking"),
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        prints.append(_hashlib.sha1(payload.encode("utf-8")).hexdigest()[:10])
    return prints


def _chain_preview(msg, limit: int = 80) -> str:
    """消息内容的一行摘要（分歧日志用）。"""
    text = getattr(msg, "content", "") or ""
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False, default=str)
        except Exception:
            text = str(text)
    text = " ".join(str(text).split())
    return (text[:limit] + "…") if len(text) > limit else text


def _rows_to_history(
    rows: list[dict],
    history_messages: list | None = None,
    *,
    image_loader=None,
) -> list:
    """把数据库历史行重建为消息链（含工具轮消息，缓存前缀保真）。

    - role='tool' 行 -> ToolMessage（tool_call_id/name 来自 tool_trace 元数据）；
    - role='assistant' 且 content 为 {"__tool_calls__": [...]} 标记 ->
      AIMessage(tool_calls=...)，即工具轮助手消息；
    - role='user' 行的 tool_trace 带 `_user_images` 元数据时，经 `image_loader`
      还原多模态 HumanMessage（与 prepare 发送口径一致）；
    - role='system' 行若为 `__kb_vision__` 标记，还原知识库视觉占位 HumanMessage
      （由 agent 节点展开为图片内容）；
    - 其余 user/assistant 行按原文还原。
    trim/滚动压缩可能在边界拆散 AIMessage 与其 ToolMessage：
    拆散时丢弃无来源的 ToolMessage、清空无结果的 tool_calls，
    避免 provider 报 "tool 消息未匹配" 错误。
    """
    out = list(history_messages or [])
    for row in rows:
        role = row.get("role")
        content = str(row.get("content") or "")
        if role == "user":
            images = None
            if image_loader is not None:
                refs = user_image_refs_from_tool_trace(row.get("tool_trace"))
                if refs:
                    try:
                        images = image_loader(refs)
                    except Exception:  # noqa: BLE001 - 图片读取失败退回纯文本
                        images = None
            if images:
                out.append(build_multimodal_question(content, images))
            else:
                out.append(HumanMessage(content=content))
        elif role == "system":
            kb_vision = parse_kb_vision_marker(content)
            if kb_vision is not None:
                text, paths = kb_vision
                out.append(
                    HumanMessage(
                        content=text,
                        additional_kwargs={KB_VISION_PATHS_KEY: list(paths)},
                    )
                )
            else:
                # D 块与轮内提示的持久化行：按原位置重建，保证前缀保真
                out.append(SystemMessage(content=content))
        elif role == "assistant":
            if content.lstrip().startswith('{"__tool_calls__"'):
                try:
                    marker = json.loads(content)
                    calls = marker.get("__tool_calls__") or []
                except Exception:
                    marker = {}
                    calls = []
                reasoning = marker.get("__reasoning__")
                extra: dict = {
                    # 无条件回传（含空串）：旧数据缺 __reasoning__ 时
                    # 补空串，避免工具轮消息无字段触发 API 400
                    "reasoning_content": (
                        reasoning if reasoning is not None else ""
                    )
                }
                # Anthropic 格式的思考块（含 signature）原样带回，请求时由
                # _AnthropicSystemNormalizer 还原成 content 块（否则工具轮 400）
                thinking = marker.get("__thinking__")
                if thinking:
                    extra["anthropic_thinking"] = list(thinking)
                out.append(
                    AIMessage(
                        content="",
                        tool_calls=calls,
                        additional_kwargs=extra,
                    )
                )
            else:
                out.append(AIMessage(content=content))
        elif role == "tool":
            meta = {}
            try:
                tt = row.get("tool_trace")
                if isinstance(tt, str):
                    tt = json.loads(tt) if tt else []
                if isinstance(tt, list) and tt and isinstance(tt[0], dict):
                    meta = tt[0]
            except Exception:
                pass
            out.append(
                ToolMessage(
                    content=content,
                    tool_call_id=str(meta.get("tool_call_id") or ""),
                    name=str(meta.get("name") or ""),
                )
            )
    # 工具轮原子性：AIMessage 的每个 tool_call 都必须有对应的 ToolMessage。
    # 不完整的工具轮（裁剪/压缩切点拆散）**整组丢弃**（该 AIMessage 与其全部
    # ToolMessage 一起丢），无归属的孤立 ToolMessage 也丢弃——绝不原地改写
    # AIMessage.tool_calls：改写后的消息与上一轮实际发送的工具轮字节不同，
    # 会让前缀缓存从该处断裂，也会抹掉模型当时据以决策的调用记录。
    result_ids = {
        m.tool_call_id for m in out if isinstance(m, ToolMessage)
    }
    complete_ids: set = set()
    for m in out:
        if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
            ids = [tc.get("id") for tc in m.tool_calls]
            if ids and all(i and i in result_ids for i in ids):
                complete_ids.update(ids)
    kept: list = []
    for m in out:
        if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
            ids = [tc.get("id") for tc in m.tool_calls]
            if ids and all(i and i in complete_ids for i in ids):
                kept.append(m)
            continue
        if isinstance(m, ToolMessage):
            if m.tool_call_id in complete_ids:
                kept.append(m)
            continue
        kept.append(m)
    return kept


def _tool_has_required_args(tool) -> bool:
    """判断工具参数 schema 是否存在必填字段（空参数兜底用）。

    MCP 工具经 _schema_to_model 转换后所有字段均为可选（Playwright MCP 的
    schema 缺陷由 _mcp_default_args 在 invoke 内补默认值），因此空参数调用
    是合法的，不应被"参数缺失"拦截；只有 schema 明确存在必填字段（或无
    schema 信息）时才拦截空参数。
    """
    schema = getattr(tool, "args_schema", None)
    if schema is None:
        return True  # 无 schema 信息，保守拦截（保持原有行为）
    try:
        fields = getattr(schema, "model_fields", None)
        if fields is None:
            fields = getattr(schema, "__fields__", None)  # pydantic v1 兼容
        if not fields:
            return False  # schema 无字段：空参数合法
        for f in fields.values():
            is_required = getattr(f, "is_required", None)
            if is_required is not None and is_required():
                return True
            if getattr(f, "required", False):
                return True
        return False
    except Exception:
        return True  # 判断失败时保守拦截



