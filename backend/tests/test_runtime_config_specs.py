"""可调项声明表（P1-2）：单一来源的键集合快照 + 派生校验 + 保存清洗。

背景：可调项原先散在三处（EDITABLE_KEYS / _INT_RANGES+_FLOAT_RANGES / _BOOL_KEYS），
新增一项要"三处同步"，漏一处就是"设置项静默不可改"。现在全部由 _SPECS 派生，
本文件用快照锁住键集合，防止重构中丢键。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import runtime_config as rc

# 2026-10-08 重构前的键集合快照（65 个）——只能增，不能减
# 2026-11-17：新增 PP-StructureV3 混合解析 7 项（pdf_parse_backend / paddle_ocr_* / url）
# 2026-12-09：新增文档 AI 元数据 2 项（kb_auto_meta_enabled / kb_auto_meta_model）
EXPECTED_EDITABLE_KEYS = {
    # 模型 / 供应商（旧的 deepseek_*/sensenova_* 键为兼容保留）
    "deepseek_api_key", "deepseek_base_url", "deepseek_model", "agent_title_model",
    "agent_summary_model", "agent_suggestion_model",
    "rag_rewrite_model",
    "kb_auto_meta_enabled", "kb_auto_meta_model",
    "chat_temperature", "main_model_vision", "data_dir",
    "paddle_ocr_url",
    # 文档解析（2026-11-17 / 2026-11-18 懒生命周期 / 2026-12-17 OCR 启动方式）
    "pdf_parse_backend", "paddle_ocr_device",
    "paddle_ocr_start_mode", "paddle_ocr_lazy_start",
    "paddle_ocr_prewarm_on_start",
    "paddle_ocr_idle_timeout_s", "paddle_ocr_pages_per_process",
    "paddle_ocr_dpi", "paddle_ocr_timeout",
    "paddle_ocr_max_image_ocr", "paddle_ocr_confidence_min",
    "paddle_ocr_vlm_fallback", "gpu_model_idle_unload_minutes",
    "kb_vision_image_answer", "kb_vision_max_images",
    "sensenova_api_key", "sensenova_base_url", "sensenova_model",
    "providers", "active_chat_provider", "active_vision_provider",
    # 联网搜索
    "web_search_provider", "web_search_max_results", "tavily_api_key",
    "exa_api_key",
    "web_search_provider_chain", "web_search_language",
    "web_search_snippet_budget", "web_search_max_per_domain",
    "web_search_domain_rules",
    "searxng_base_url", "searxng_engines",
    # 存储保留（2026-11-25 维护面板）
    "retention_traces_days", "retention_ocr_cache_days",
    "retention_agent_runs_days", "retention_conversations_days",
    # 成本护栏
    "cost_budget_monthly_cny", "cost_warn_ratio", "cost_guard_action",
    # 技能与工具
    "skills_enabled", "skills_full_view_max_chars",
    "skills_view_dedup", "skills_usage_tracking", "skills_curator_stale_days",
    "advanced_tools_enabled",
    "agent_task_max_iterations", "agent_task_max_failures",
    "agent_max_iterations", "agent_max_failures",
    "agent_max_dispatch_rounds", "agent_llm_stall_timeout_s",
    "task_mode_detect", "agent_subagents_enabled", "agent_subagent_max_rounds",
    "handoff_enabled", "handoff_max_children", "handoff_max_active_root",
    "agent_subagent_max_llm_calls",
    # 检索限流（2026-12-04）：Agent 知识库相关度下限 + 每 run 检索次数预算
    "agent_kb_min_score", "agent_search_max_calls", "agent_task_search_max_calls",
    "knowledge_base_enabled", "ocr_enabled",
    "plan_mode_allowed",
    # 检索与上下文 / 记忆
    "kb_chat_min_score", "crag_fallback_enabled", "crag_min_score",
    "vision_max_images", "history_max_messages", "history_max_tokens",
    "auto_compact_at_pct",
    "context_budget_override",
    # 上下文预算/摘要（2026-12 上页：窗口预留 + 按类别预算与摘要上限）
    "context_window_reserve",
    "history_budget_general", "history_budget_knowledge", "history_budget_coding",
    "history_budget_writing", "history_budget_translate", "history_budget_learning",
    "summary_max_chars", "summary_max_chars_general", "summary_max_chars_knowledge",
    "summary_max_chars_coding", "summary_max_chars_writing", "summary_max_chars_translate",
    "summary_max_chars_learning",
    "project_memory_max_chars",
    # 认知库与学习闭环 V2（2026-12-25 / P2-12）：15 learning_* + 3 cognition_*
    "cognition_enabled", "cognition_index_max_chars", "cognition_semantic_fallback",
    "learning_enabled", "learning_review_enabled",
    "learning_review_on_task_end", "learning_review_on_session_idle",
    "learning_review_idle_minutes", "learning_review_min_new_messages",
    "learning_review_max_per_day", "learning_manual_cooldown_minutes",
    "learning_auto_save_memory",
    "learning_auto_enable_skills", "learning_auto_save_knowledge",
    "learning_review_days", "learning_preference_review_days",
    "learning_retention_days", "learning_skill_digest_enabled",
    "checkpoint_keep_per_thread",
    "verify_command", "verify_auto_detect", "verify_max_retries",
    # 受控执行与审批
    "tool_workspace", "command_allowlist", "command_timeout", "command_sandbox",
    "sandbox_image", "sandbox_workspace_readonly", "sandbox_auto_allow",
    "webclip_allow_private",
    "tool_permission_mode",
    "permission_timeout", "permission_strict_mode", "skill_sandbox_enabled", "reasoning_summary_enabled",
    # 权限分类器（Phase 3 §3.5，默认关闭）
    "permission_classifier_enabled", "permission_classifier_model",
    # Docker 沙箱增强 + 密钥 OS 凭据库（Phase 3 可选）
    "sandbox_container_mode", "sandbox_network", "sandbox_egress_proxy",
    "sandbox_container_idle_minutes", "credential_store_mode",
    "project_memory_file", "mcp_enabled", "mcp_output_max_chars",
    "trajectory_compress_enabled",
    # 嵌入 / 重排
    "embedding_provider", "embedding_api_base_url", "embedding_api_key",
    "embedding_api_model",
    "reranker_provider", "reranker_api_base_url", "reranker_api_key",
    "reranker_api_model",
    # 多嵌入模型 / 多索引切换
    "embedding_models", "active_embedding_model",
    "reranker_models", "active_reranker_model",
    # 扩展官方源 / 镜像 / 目录签名（2026-12-17）
    "extension_catalog_url", "extension_catalog_public_key",
    "provisioning_opensearch_url", "provisioning_python_url",
    "provisioning_pip_index_url", "provisioning_paddle_index_url",
    "provisioning_torch_index_url", "provisioning_model_sources",
    "provisioning_hf_endpoint", "provisioning_modelscope_endpoint",
    "provisioning_paddle_model_source",
}


def test_provider_vision_capability():
    from app.runtime_config import provider_vision_capability

    # 明确不支持：即使声明模型也 false
    assert provider_vision_capability({"supports_vision": False, "vision_models": ["*-vl-*"]}) is False
    # 模型列表优先：匹配/不匹配
    assert provider_vision_capability(
        {"supports_vision": True, "model": "deepseek-v4.1-flash", "vision_models": ["*-vl-*"]}
    ) is False
    assert provider_vision_capability(
        {"supports_vision": True, "model": "qwen2-vl-7b", "vision_models": ["*-vl-*"]}
    ) is True
    # 供应商声明支持且未限定模型
    assert provider_vision_capability({"supports_vision": True}) is True
    # 未声明：None（由调用方回退旧全局）
    assert provider_vision_capability({"model": "text-model"}) is None


def test_provider_context_window():
    """窗口声明：模型通配符 > 接口级默认 > 未声明（None）。"""
    from app.runtime_config import provider_context_window

    assert provider_context_window(None) is None
    assert provider_context_window({"model": "x"}) is None
    assert provider_context_window({"context_window": 64000}) == 64000
    assert (
        provider_context_window(
            {
                "model": "deepseek-v4.1-flash",
                "context_window": 64000,
                "model_context_windows": {"deepseek-v4*": 128000},
            }
        )
        == 128000
    )
    assert (
        provider_context_window(
            {
                "model": "qwen2.5",
                "context_window": 64000,
                "model_context_windows": {"deepseek-v4*": 128000},
            }
        )
        == 64000
    )


def test_validate_providers_keeps_capability_fields():
    """保存供应商时视觉/窗口声明不得被清洗丢弃（2026-12 修 vision 字段丢失）。"""
    from app.runtime_config import _validate_providers

    cleaned = _validate_providers(
        [
            {
                "id": "p1",
                "name": "x",
                "type": "chat",
                "base_url": "https://a.example.com",
                "api_key": "sk-1",
                "model": "deepseek-v4.1-flash",
                "supports_vision": True,
                "vision_models": ["deepseek-v4.1-flash", "*-vl-*"],
                "context_window": 128000,
                "model_context_windows": {
                    "deepseek-v4*": 128000,
                    "qwen*": "bad",
                    "": 1,
                },
            }
        ]
    )
    entry = cleaned[0]
    assert entry["supports_vision"] is True
    assert entry["vision_models"] == ["deepseek-v4.1-flash", "*-vl-*"]
    assert entry["context_window"] == 128000
    assert entry["model_context_windows"] == {"deepseek-v4*": 128000}


def test_resolve_ocr_start_mode_prefers_new_key_and_maps_legacy(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    # 缺省 / 默认 → on_demand
    assert rc.resolve_ocr_start_mode(SimpleNamespace()) == "on_demand"
    assert (
        rc.resolve_ocr_start_mode(SimpleNamespace(paddle_ocr_start_mode="on_demand"))
        == "on_demand"
    )
    # 新键非默认值直接生效
    for mode in ("background", "always_on", "manual"):
        assert (
            rc.resolve_ocr_start_mode(SimpleNamespace(paddle_ocr_start_mode=mode))
            == mode
        )
    # 兼容旧开关（旧 DB 覆盖 / 旧配置）
    assert (
        rc.resolve_ocr_start_mode(
            SimpleNamespace(
                paddle_ocr_start_mode="on_demand",
                paddle_ocr_prewarm_on_start=True,
            )
        )
        == "background"
    )
    assert (
        rc.resolve_ocr_start_mode(
            SimpleNamespace(
                paddle_ocr_start_mode="on_demand",
                paddle_ocr_lazy_start=False,
            )
        )
        == "manual"
    )


def test_save_ocr_start_mode_syncs_legacy_switches(clean_overrides):
    merged = _save({"paddle_ocr_start_mode": "always_on"})
    assert merged["paddle_ocr_start_mode"] == "always_on"
    assert merged["paddle_ocr_lazy_start"] is True
    assert merged["paddle_ocr_prewarm_on_start"] is True
    merged = _save({"paddle_ocr_start_mode": "manual"})
    assert merged["paddle_ocr_lazy_start"] is False
    assert merged["paddle_ocr_prewarm_on_start"] is False
    merged = _save({"paddle_ocr_start_mode": "on_demand"})
    assert merged["paddle_ocr_lazy_start"] is True
    assert merged["paddle_ocr_prewarm_on_start"] is False


def test_editable_keys_snapshot():
    assert rc.EDITABLE_KEYS == EXPECTED_EDITABLE_KEYS, (
        "可调项集合发生变化：新增项请同步本快照；"
        f"缺失={sorted(EXPECTED_EDITABLE_KEYS - rc.EDITABLE_KEYS)} "
        f"多余={sorted(rc.EDITABLE_KEYS - EXPECTED_EDITABLE_KEYS)}"
    )


def test_derived_maps_consistent():
    # 派生表必须覆盖且仅覆盖声明表里的对应类型
    assert set(rc._INT_RANGES) == {k for k, s in rc._SPECS.items() if s.kind == "int"}
    assert set(rc._FLOAT_RANGES) == {k for k, s in rc._SPECS.items() if s.kind == "float"}
    assert set(rc._BOOL_KEYS) == {k for k, s in rc._SPECS.items() if s.kind == "bool"}
    assert set(rc._ENUM_KEYS) == {k for k, s in rc._SPECS.items() if s.kind == "enum"}
    assert set(rc._STR_KEYS) == {k for k, s in rc._SPECS.items() if s.kind == "str"}
    # 区间必须有序、枚举必须有取值
    for key, (lo, hi) in list(rc._INT_RANGES.items()) + list(rc._FLOAT_RANGES.items()):
        assert lo < hi, f"{key} 区间非法：{lo}..{hi}"
    for key, choices in rc._ENUM_KEYS.items():
        assert choices, f"{key} 枚举为空"
    # 类型化键必须是可调项的子集
    assert set(rc._SPECS) <= rc.EDITABLE_KEYS


def test_editable_schema_covers_all_keys_and_leaks_nothing():
    rows = rc.editable_schema()
    by_key = {r["key"]: r for r in rows}
    assert set(by_key) == rc.EDITABLE_KEYS
    for key, row in by_key.items():
        if key.endswith("api_key"):
            assert row["default"] is None, f"{key} 不应在 schema 里暴露默认密钥"
            assert row["recommended"] is None
        assert row["kind"] in ("int", "float", "bool", "enum", "str")
        assert "recommended" in row
        if key in rc._SPECS:
            # 所有类型化设置项都必须有默认值与推荐值
            assert row["default"] is not None, f"{key} 缺少默认值"
            assert row["recommended"] is not None, f"{key} 缺少推荐值"


def test_editable_schema_has_labels_for_typed_keys():
    """类型化键必须带展示名与分组（设置页据此渲染，新增项别忘了填）。"""
    for row in rc.editable_schema():
        if row["key"] in rc._SPECS:
            assert row["label"], f"{row['key']} 缺少 label"
            assert row["group"] != "other", f"{row['key']} 缺少 group"


# ---------------- 保存清洗（声明表驱动的校验） ----------------


@pytest.fixture()
def clean_overrides(monkeypatch):
    """隔离 _overrides 全局态，并把 repo.set_meta 换成内存写入。"""
    monkeypatch.setattr(rc, "_overrides", {})
    saved: dict = {}
    monkeypatch.setattr(
        "app.db.repository.set_meta",
        lambda db, key, value: saved.__setitem__(key, value),
    )
    return saved


def _save(updates: dict) -> dict:
    return rc.save_overrides(db=None, updates=updates, settings=None)


def test_history_budget_spec_allows_400k():
    """1M 窗口模型下历史预算默认/上限支持 400K（2026-11-09 调整）。"""
    spec = rc._SPECS["history_max_tokens"]
    assert spec.default == 400000
    assert spec.lo <= 400000 <= spec.hi


def test_auto_compact_spec_default_and_range(clean_overrides):
    spec = rc._SPECS["auto_compact_at_pct"]
    assert spec.kind == "int"
    assert spec.default == 90
    assert spec.lo == 50 and spec.hi == 100
    merged = _save({"auto_compact_at_pct": 200})
    assert merged["auto_compact_at_pct"] == 100
    merged = _save({"auto_compact_at_pct": 10})
    assert merged["auto_compact_at_pct"] == 50


def test_context_budget_override_spec_default_and_range(clean_overrides):
    spec = rc._SPECS["context_budget_override"]
    assert spec.kind == "int"
    assert spec.default == 0
    assert spec.lo == 0 and spec.hi == 1_000_000
    merged = _save({"context_budget_override": 500000})
    assert merged["context_budget_override"] == 500000
    merged = _save({"context_budget_override": 9_000_000})
    assert merged["context_budget_override"] == 1_000_000
    merged = _save({"context_budget_override": -1})
    assert merged["context_budget_override"] == 0


def test_zero_iteration_budget_allowed(clean_overrides):
    """工具调用上限 0=不限制（2026-12-31）：允许保存 0，负数夹到 0。"""
    merged = _save({"agent_max_iterations": 0, "agent_task_max_iterations": 0})
    assert merged["agent_max_iterations"] == 0
    assert merged["agent_task_max_iterations"] == 0
    merged = _save({"agent_max_iterations": -5, "agent_task_max_iterations": 9999})
    assert merged["agent_max_iterations"] == 0
    assert merged["agent_task_max_iterations"] == 500


def test_iteration_budget_specs_default_unlimited(clean_overrides):
    """两档工具预算默认都是 0=不限制；保存与默认相同的值不再固化进覆盖。"""
    for key in ("agent_max_iterations", "agent_task_max_iterations"):
        assert rc._SPECS[key].default == 0
        merged = rc.save_overrides(
            db=None,
            updates={key: 0},
            settings=SimpleNamespace(**{key: 0}),
        )
        assert key not in merged


def test_legacy_budget_default_override_migrated():
    """旧版保存固化的 20/50 默认覆盖要清理；自定义值保留。"""
    data = {
        "agent_max_iterations": 20,
        "agent_task_max_iterations": 50,
        "agent_max_failures": 3,
    }
    removed = rc._migrate_legacy_budget_defaults(data)
    assert set(removed) == {"agent_max_iterations", "agent_task_max_iterations"}
    assert data == {"agent_max_failures": 3}
    custom = {"agent_max_iterations": 30, "agent_task_max_iterations": 80}
    assert rc._migrate_legacy_budget_defaults(custom) == []
    assert custom["agent_task_max_iterations"] == 80


def test_prune_default_overrides_keeps_custom_and_env(clean_overrides):
    """等于未覆盖 settings 值（含 env）的标量覆盖被清理；自定义/结构键跳过。"""
    settings = SimpleNamespace(
        agent_max_failures=3,
        agent_max_iterations=0,
        command_timeout=90,
        providers=None,
        tool_permission_mode="auto",
    )
    data = {
        "agent_max_failures": 3,
        "agent_max_iterations": 20,
        "command_timeout": 60,
        "providers": [{"id": "x"}],
        "tool_permission_mode": "auto",
    }
    removed = rc._prune_default_overrides(data, settings=settings)
    assert removed == ["agent_max_failures"]
    assert "agent_max_failures" not in data
    assert data["agent_max_iterations"] == 20
    assert data["command_timeout"] == 60
    assert data["providers"] == [{"id": "x"}]
    assert data["tool_permission_mode"] == "auto"


def test_save_overrides_clamps_numbers(clean_overrides):
    merged = _save(
        {
            "agent_max_iterations": 9999,
            "agent_max_failures": 0,
            "kb_chat_min_score": 5.0,
            "command_timeout": 99999,
            "permission_timeout": -5,
            "history_max_tokens": "not-a-number",
        }
    )
    assert merged["agent_max_iterations"] == 200
    assert merged["agent_max_failures"] == 1
    assert merged["kb_chat_min_score"] == 1.0
    assert merged["command_timeout"] == 300
    assert merged["permission_timeout"] == 0, "0=无限等待，必须允许保存（不能被夹到 30）"
    assert "history_max_tokens" not in merged, "非数值应跳过该键，不影响其它键"


def test_save_overrides_rejects_bad_enum_and_keeps_good_one(clean_overrides):
    merged = _save(
        {
            "tool_permission_mode": "yolo",
            "command_sandbox": "docker",
            "web_search_provider": "bogus",
        }
    )
    assert "tool_permission_mode" not in merged
    assert merged["command_sandbox"] == "docker"
    assert "web_search_provider" not in merged
    # Exa 搜索供应商是合法枚举值
    assert _save({"web_search_provider": "exa"})["web_search_provider"] == "exa"


def test_save_overrides_coerces_bools(clean_overrides):
    merged = _save({"mcp_enabled": 0, "skills_enabled": "1"})
    assert merged["mcp_enabled"] is False
    assert merged["skills_enabled"] is True


def test_save_overrides_ignores_unknown_and_empty_secrets(clean_overrides):
    merged = _save({"not_a_key": 1, "deepseek_api_key": "   "})
    assert "not_a_key" not in merged
    assert "deepseek_api_key" not in merged  # 空串表示"不修改"


# ---------------- effective / effective_or 语义 ----------------


def test_effective_reads_settings_attr_not_shadowed(monkeypatch):
    """回归：旧实现里 effective(key, default) 会忽略 settings（env/config）值。"""
    monkeypatch.setattr(rc, "_overrides", {})
    settings = SimpleNamespace(advanced_tools_enabled=False, mcp_enabled=True)
    assert rc.effective(settings, "advanced_tools_enabled") is False
    assert rc.effective(settings, "mcp_enabled") is True
    assert rc.effective(settings, "missing_key") is None


def test_effective_or_falls_back_only_when_missing(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    settings = SimpleNamespace(skills_enabled=None, mcp_enabled=True)
    assert rc.effective_or(settings, "skills_enabled", True) is True
    assert rc.effective_or(settings, "mcp_enabled", False) is True
    assert rc.effective_or(settings, "not_a_field", "ask") == "ask"


def test_db_override_wins_over_settings_and_fallback(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {"mcp_enabled": False})
    settings = SimpleNamespace(mcp_enabled=True)
    assert rc.effective(settings, "mcp_enabled") is False
    assert rc.effective_or(settings, "mcp_enabled", True) is False


def test_advanced_tools_guard_reads_default_true(monkeypatch):
    """回归：/api/advanced 的受控执行开关曾因 default=False 读不到默认 True。"""
    from app.config import Settings

    monkeypatch.setattr(rc, "_overrides", {})
    settings = Settings()  # 默认 advanced_tools_enabled=True
    assert rc.effective_or(settings, "advanced_tools_enabled", True) is True
