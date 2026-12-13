"""Parental controls (fork): settings, gates, budget, screening, log, PIN,
and the Anthropic provider path in pxh.m5 that enforces the budget."""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def p(monkeypatch, tmp_path):
    monkeypatch.setenv("PX_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("PX_PARENTAL_FORCE_OFF", raising=False)
    from pxh import parental
    return parental


def _at(hour):
    return dt.datetime(2026, 12, 13, hour, 30).astimezone()


def test_defaults_are_on_and_motion_locked(p):
    assert p.enabled()
    with patch.object(p, "_now", return_value=_at(12)):
        assert p.motion_allowed() == (False, "driving is locked")


def test_corrupt_settings_fail_closed(p):
    (p.parental_dir() / "config.json").write_text("{not json")
    assert p.enabled()
    assert p.motion_allowed()[0] is False
    assert p.max_motor_speed() == 0


def test_unlock_then_quiet_hours_still_win(p):
    p.unlock_motion(10)
    with patch.object(p, "_now", return_value=_at(12)):
        assert p.motion_allowed() == (True, "unlocked by parent")
    with patch.object(p, "_now", return_value=_at(21)):
        assert p.motion_allowed() == (False, "quiet hours")
    p.lock_motion()
    with patch.object(p, "_now", return_value=_at(12)):
        assert p.motion_allowed()[0] is False


@pytest.mark.parametrize("start,end,hour,quiet", [
    (20, 7, 21, True), (20, 7, 3, True), (20, 7, 7, False), (20, 7, 12, False),
    (13, 15, 14, True), (13, 15, 15, False), (8, 8, 8, False),
])
def test_quiet_window(p, start, end, hour, quiet):
    settings = {**p.DEFAULTS, "quiet_start_h": start, "quiet_end_h": end}
    assert p.in_quiet_hours(now=_at(hour), settings=settings) is quiet


def test_gate_blocks_personas_blocked_tools_and_locked_motion(p):
    with patch.object(p, "_now", return_value=_at(12)):
        assert p.gate_tool("tool_voice", "spark")[0]
        assert not p.gate_tool("tool_voice", "vixen")[0]
        assert not p.gate_tool("tool_chat_vixen", "spark")[0]
        assert not p.gate_tool("tool_blog", "")[0]
        allowed, why = p.gate_tool("tool_drive", "spark")
        assert not allowed and "grown-up" in why
        p.unlock_motion(5)
        assert p.gate_tool("tool_drive", "spark")[0]


def test_controls_off_allows_everything(p):
    p.save_settings({**p.DEFAULTS, "enabled": False})
    assert p.gate_tool("tool_chat_vixen", "vixen") == (True, "")
    assert p.motion_allowed()[0]
    assert p.system_prefix() == ""
    assert p.screen_text("beer")[1] is None


def test_screen_replaces_and_reports(p):
    assert p.screen_text("Dinosaurs were huge!") == ("Dinosaurs were huge!", None)
    text, reason = p.screen_text("Grab a BEER and relax")
    assert text == p.SAFE_FALLBACK_LINE and "beer" in reason
    # whole words only: "Scunthorpe" and "class" must pass
    assert p.screen_text("I visited Scunthorpe for class")[1] is None


def test_budget_counts_requests_and_tokens(p):
    p.save_settings({**p.DEFAULTS, "daily_model_requests": 2, "daily_model_tokens": 1000})
    assert p.model_budget_ok()[0]
    p.record_model_usage(100)
    p.record_model_usage(100)
    ok, reason = p.model_budget_ok()
    assert not ok and "request" in reason
    p.save_settings({**p.DEFAULTS, "daily_model_requests": 99, "daily_model_tokens": 150})
    assert "token" in p.model_budget_ok()[1]


def test_files_are_private(p):
    p.log_activity("heard", {"text": "hi"})
    p.set_pin("2468")
    d = p.parental_dir()
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    for name in ("activity.jsonl", "pin.json"):
        assert stat.S_IMODE(os.stat(d / name).st_mode) == 0o600
    assert "2468" not in (d / "pin.json").read_text()


def test_pin(p):
    with pytest.raises(ValueError):
        p.set_pin("12")
    p.set_pin("13579")
    assert p.verify_pin("13579") and not p.verify_pin("13578")


def test_activity_roundtrip(p):
    for i in range(5):
        p.log_activity("said", {"text": f"line {i}"})
    entries = p.read_activity(3)
    assert [e["text"] for e in entries] == ["line 2", "line 3", "line 4"]


# --- pxh.m5 Anthropic provider + parental enforcement -----------------------

def _anthropic_reply(text="Hello!", tin=12, tout=5):
    inner = MagicMock()
    inner.read.return_value = json.dumps({
        "model": "claude-test", "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn", "usage": {"input_tokens": tin, "output_tokens": tout},
    }).encode()
    cm = MagicMock()
    cm.__enter__.return_value = inner
    cm.__exit__.return_value = False
    return cm


@pytest.fixture
def m5(monkeypatch, tmp_path, p):
    monkeypatch.setenv("PX_M5_SPARK_MODEL", "claude-test")
    monkeypatch.setenv("PX_M5_SPARK_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    from pxh import m5 as mod
    mod.reset_for_tests()
    yield mod
    mod.reset_for_tests()


def test_anthropic_request_shape_and_usage(m5, p):
    with patch("urllib.request.urlopen", return_value=_anthropic_reply()) as call:
        result = m5.ask_m5("voice_turn", "hi robot", "You are Spark.",
                           images=["iVBORw0KGgoAAA"])
    assert result.status == "available" and result.response == "Hello!"
    assert (result.prompt_eval_count, result.eval_count, result.backend) == (12, 5, "anthropic")
    req = call.call_args[0][0]
    assert req.full_url == "https://api.anthropic.com/v1/messages"
    assert req.get_header("X-api-key") == "test-key"
    body = json.loads(req.data)
    assert body["system"].startswith("PARENTAL CONTROLS ARE ON")
    assert body["system"].endswith("You are Spark.")
    assert body["messages"][0]["content"][0]["source"]["media_type"] == "image/png"
    assert body["messages"][0]["content"][-1] == {"type": "text", "text": "hi robot"}
    assert p.usage_today() == {"requests": 1, "tokens": 17}


def test_budget_exhausted_refuses_without_network(m5, p):
    p.save_settings({**p.DEFAULTS, "daily_model_requests": 0})
    with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
        result = m5.ask_m5("voice_turn", "hi", "sys")
    assert result.status == "busy" and "limit" in result.error


def test_missing_key_fails_closed(m5, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("CLAUDE_TOKEN", raising=False)
    with patch("urllib.request.urlopen", side_effect=AssertionError("network")):
        result = m5.ask_m5("voice_turn", "hi", "sys")
    assert result.status == "bad_response" and "ANTHROPIC_API_KEY" in result.error


def test_overloaded_is_busy_not_an_outage(m5):
    import io
    import urllib.error
    err = urllib.error.HTTPError("u", 529, "overloaded", {}, io.BytesIO(b"{}"))
    with patch("urllib.request.urlopen", side_effect=err):
        assert m5.ask_m5("voice_turn", "hi", "sys").status == "busy"
    assert m5.circuit_summary().get("status") is None
