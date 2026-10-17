"""Wroom carried behaviours, re-pinned on v0.22.2 (portage 2026-10-17)."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

from tools.budget_config import DEFAULT_BUDGET, WROOM_BRIEF_INLINE_BUDGET_CHARS
from tools.tool_result_storage import PERSISTED_OUTPUT_TAG, maybe_persist_tool_result


# ── budget: the canonical Notion brief reaches the model whole ──────────────
def test_complete_notion_brief_stays_inline():
    env = MagicMock()
    content = "n" * 100_375
    assert maybe_persist_tool_result(content=content, tool_name="mcp_docs_API_get_block_children",
                                     tool_use_id="brief", env=env) == content
    env.execute.assert_not_called()


def test_only_block_children_gets_raised_threshold():
    env = MagicMock()
    env.execute.return_value = {"output": "", "returncode": 0}
    r = maybe_persist_tool_result(content="n" * 100_375, tool_name="mcp_docs_API_post_search",
                                  tool_use_id="s", env=env)
    assert PERSISTED_OUTPUT_TAG in r


def test_brief_beyond_budget_is_persisted():
    env = MagicMock()
    env.execute.return_value = {"output": "", "returncode": 0}
    r = maybe_persist_tool_result(content="n" * (WROOM_BRIEF_INLINE_BUDGET_CHARS + 10_000),
                                  tool_name="mcp_docs_API_get_block_children", tool_use_id="b", env=env)
    assert PERSISTED_OUTPUT_TAG in r


def test_threshold_resolution():
    assert DEFAULT_BUDGET.resolve_threshold("mcp_x_API_get_block_children") >= 120_000


# ── file safety: ssh keys and pem are unreadable ────────────────────────────
def test_ssh_and_pem_reads_blocked():
    from agent.file_safety import get_read_block_error
    assert get_read_block_error(os.path.expanduser("~/.ssh/id_ed25519"))
    assert get_read_block_error("/tmp/some/cert.pem")
    assert get_read_block_error("/tmp/some/notes.txt") is None


# ── toolsets: cockpit read-only tools are core ──────────────────────────────
def test_cockpit_toolset_registered():
    import toolsets
    assert "wroom_cockpit_ro" in toolsets._HERMES_CORE_TOOLS
    assert "wroom_docker_status_ro" in toolsets._HERMES_CORE_TOOLS


def test_cockpit_tools_register():
    import importlib
    from tools.registry import registry
    importlib.import_module("tools.wroom_cockpit_tools")
    names = set(registry.get_all_tool_names()) if hasattr(registry, "get_all_tool_names") else set(getattr(registry, "_tools", {}))
    assert "wroom_cockpit_ro" in names


# ── custom provider: strict endpoints never see replay-only fields ──────────
def test_custom_profile_strips_reasoning_replay():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location(
        "wroom_custom_profile", pathlib.Path(__file__).resolve().parents[2] / "plugins/model-providers/custom/__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    prof = mod.CustomProfile.__new__(mod.CustomProfile)
    msgs = [{"role": "assistant", "content": "x", "reasoning_content": "r",
             "tool_calls": [{"id": "1", "extra_content": {}, "function": {"name": "f", "arguments": "{}"}}]}]
    out = prof.prepare_messages(msgs)
    assert "reasoning_content" not in out[0] and "extra_content" not in out[0]["tool_calls"][0]
    assert "reasoning_content" in msgs[0]  # input untouched


# ── plugin_llm: JSON answer in reasoning_content is recovered ───────────────
def _resp(content, reasoning):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, reasoning_content=reasoning))])


def test_plugin_llm_json_fallback():
    from agent.plugin_llm import _extract_text
    assert _extract_text(_resp("hello", "ignored")) == "hello"
    assert _extract_text(_resp("", '{"a": 1}')) == '{"a": 1}'
    assert _extract_text(_resp("", 'thinking... {"a": "x\\"y"} done')) == '{"a": "x\\"y"}'
    assert _extract_text(_resp("", "just private reasoning")) == ""


# ── reply header trim (perso-sante "[Santé]") ───────────────────────────────
def test_reply_header_trim():
    from gateway.response_filters import strip_text_before_reply_header as f
    assert f("Je regarde...\n[Santé] Réponse", "[Santé]") == "[Santé] Réponse"
    assert f("[Santé] Réponse", "[Santé]") == "[Santé] Réponse"
    assert f("pas d'en-tête", "[Santé]") == "pas d'en-tête"
    assert f("inline [Santé] ici", "[Santé]") == "inline [Santé] ici"


# ── complexity router imports on v0.22 ──────────────────────────────────────
def test_complexity_router_imports():
    import agent.complexity_router as cr
    assert callable(cr.route)


# ── standalone named gateway ticks only its own cron store ──────────────────
def test_standalone_profile_ticks_only_itself(tmp_path, monkeypatch):
    import gateway.run as gr
    import hermes_cli.profiles as hp
    home = tmp_path / "profiles" / "vision"; home.mkdir(parents=True)
    monkeypatch.setattr(gr, "_multiplex_profile_homes", lambda c: [("default", tmp_path), ("ops", tmp_path / "ops")])
    monkeypatch.setattr(hp, "get_active_profile_name", lambda: "vision")
    monkeypatch.setattr(hp, "get_profile_dir", lambda n: home)
    monkeypatch.setattr(hp, "profile_is_standalone", lambda h: True)
    assert gr._cron_tick_profile_homes(None) == [("vision", home)]
    monkeypatch.setattr(hp, "profile_is_standalone", lambda h: False)
    assert [n for n, _ in gr._cron_tick_profile_homes(None)] == ["default", "ops", "vision"]
