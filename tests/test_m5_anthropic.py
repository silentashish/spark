"""Fork: the Anthropic provider in pxh.m5, the disabled-tool gate in the voice
loop, and the configurable home time zone."""
from __future__ import annotations

import datetime as dt
import io
import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest


def _reply(text="Hello!", usage=None):
    inner = MagicMock()
    inner.read.return_value = json.dumps({
        "model": "claude-test", "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": usage or {"input_tokens": 12, "output_tokens": 5},
    }).encode()
    cm = MagicMock()
    cm.__enter__.return_value = inner
    cm.__exit__.return_value = False
    return cm


@pytest.fixture
def m5(monkeypatch, tmp_path):
    monkeypatch.setenv("PX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PX_M5_SPARK_MODEL", "claude-test")
    monkeypatch.setenv("PX_M5_SPARK_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("PX_M5_SPARK_EFFORT", raising=False)
    from pxh import m5 as mod
    mod.reset_for_tests()
    yield mod
    mod.reset_for_tests()


def test_request_shape(m5):
    with patch("urllib.request.urlopen", return_value=_reply()) as call:
        result = m5.ask_m5("voice_turn", "hi robot", "You are Spark.",
                           images=["iVBORw0KGgoAAA"])
    assert result.status == "available" and result.response == "Hello!"
    assert (result.prompt_eval_count, result.eval_count, result.backend) == (12, 5, "anthropic")
    req = call.call_args[0][0]
    assert req.full_url == "https://api.anthropic.com/v1/messages"
    assert req.get_header("X-api-key") == "test-key"
    body = json.loads(req.data)
    assert body["system"] == [{"type": "text", "text": "You are Spark.",
                               "cache_control": {"type": "ephemeral"}}]
    assert body["output_config"] == {"effort": "low"}
    content = body["messages"][0]["content"]
    assert content[0]["source"]["media_type"] == "image/png"
    assert content[-1] == {"type": "text", "text": "hi robot"}


def test_effort_is_configurable_and_can_be_omitted(m5, monkeypatch):
    monkeypatch.setenv("PX_M5_SPARK_EFFORT", "medium")
    with patch("urllib.request.urlopen", return_value=_reply()) as call:
        m5.ask_m5("voice_turn", "hi", "sys")
    assert json.loads(call.call_args[0][0].data)["output_config"] == {"effort": "medium"}
    monkeypatch.setenv("PX_M5_SPARK_EFFORT", "")
    with patch("urllib.request.urlopen", return_value=_reply()) as call:
        m5.ask_m5("voice_turn", "hi", "sys")
    assert "output_config" not in json.loads(call.call_args[0][0].data)


def test_cached_tokens_count_as_input(m5):
    usage = {"input_tokens": 40, "output_tokens": 9,
             "cache_read_input_tokens": 1500, "cache_creation_input_tokens": 0}
    with patch("urllib.request.urlopen", return_value=_reply(usage=usage)):
        result = m5.ask_m5("voice_turn", "hi", "sys")
    assert (result.prompt_eval_count, result.eval_count) == (1540, 9)


def test_missing_key_fails_closed(m5, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("CLAUDE_TOKEN", raising=False)
    with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
        result = m5.ask_m5("voice_turn", "hi", "sys")
    assert result.status == "bad_response" and "ANTHROPIC_API_KEY" in result.error


def test_overloaded_is_busy_not_an_outage(m5):
    err = urllib.error.HTTPError("u", 529, "overloaded", {}, io.BytesIO(b"{}"))
    with patch("urllib.request.urlopen", side_effect=err):
        assert m5.ask_m5("voice_turn", "hi", "sys").status == "busy"
    assert m5.circuit_summary().get("status") is None


def test_disabled_tools_are_refused_and_tables_stay_consistent(monkeypatch):
    from pxh import voice_loop as vl
    monkeypatch.setenv("PX_PROFILE", "companion")
    assert vl.FORK_DISABLED_TOOLS <= vl.ALLOWED_TOOLS
    for tool in ("tool_chat_vixen", "tool_quiet", "tool_dopamine_menu", "tool_weather"):
        with pytest.raises(vl.VoiceLoopError, match="not available"):
            vl.validate_action({"tool": tool, "params": {}})


def test_prompt_lists_no_disabled_tool():
    from pxh import voice_loop as vl
    text = vl.PERSONA_PROMPTS["spark"].read_text(encoding="utf-8")
    for tool in vl.FORK_DISABLED_TOOLS:
        assert tool + ":" not in text and tool + " " not in text, tool


def test_home_tz_from_env(monkeypatch):
    from pxh import time as pxtime
    now = dt.datetime(2026, 12, 13, 18, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setenv("PX_TZ", "America/Chicago")
    assert "America/Chicago, UTC-06:00" in pxtime.local_time_line(now=now)
    monkeypatch.delenv("PX_TZ")
    assert "Australia/Hobart" in pxtime.local_time_line(now=now)


def test_other_profiles_keep_upstream_tools(monkeypatch):
    from pxh import voice_loop as vl
    monkeypatch.delenv("PX_PROFILE", raising=False)
    assert vl.disabled_tools() == frozenset()


def test_companion_utterance_ends_after_one_call_unless_data_came_back(monkeypatch):
    from pxh import voice_loop as vl
    assert vl.utterance_done("tool_voice", 0)
    assert vl.utterance_done("tool_describe_scene", 0)   # speaks for itself
    assert vl.utterance_done("tool_sonar", 1)            # failed: spoken notice, stop
    assert not vl.utterance_done("tool_sonar", 0)        # reading must be reported
    assert "camera" in vl.failure_line("tool_describe_scene")
    assert vl.failure_line("tool_nonexistent") == "Sorry, that didn't work."
    assert vl.REPORT_BACK_TOOLS <= vl.ALLOWED_TOOLS
