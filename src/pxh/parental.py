"""Parental controls: one module, enforced at the chokepoints that cannot be bypassed.

Where each control is enforced, and why there:

- **Motion lock and quiet hours for motors** — the `picarx` safety wrapper
  (`hwshim/picarx`). Every wheel command from every tool and daemon goes
  through `Picarx.set_motor_speed`, so one check covers all of them.
- **Daily model cap and kid-safe rules** — `pxh.m5.ask_m5`. Every model call
  goes through it.
- **Reply screening and the spoken-text log** — `bin/tool-voice`, the
  speech output used by the voice loop and the cognitive daemon.
- **Persona lock, blocked tools and the heard-text log** — the voice loop's
  dispatch, the one place a child's words become an action.

State lives in ``<state>/parental/`` with mode 0700; files in it are 0600.
The child has no shell on the robot, so file permissions plus a PIN on every
change are the boundary. Settings are changed only with ``bin/px-parent``.

Fail closed: if the settings cannot be read, motion is locked and the
kid-safe rules stay on.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

# Tools that turn the wheels. (tool_perform is camera servos and speech only.)
MOTION_TOOLS = frozenset({
    "tool_drive", "tool_circle", "tool_figure8", "tool_wander",
})
# Adult personas, publishing, open web research, and starting the network API.
BLOCKED_TOOLS = frozenset({
    "tool_chat", "tool_chat_vixen", "tool_blog", "tool_announce",
    "tool_research", "tool_compose", "tool_api_start",
})
ALLOWED_PERSONAS = frozenset({"", "spark"})

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # Local wall-clock hours. start > end means the window crosses midnight.
    "quiet_start_h": 20,
    "quiet_end_h": 7,
    "daily_model_requests": 300,
    "daily_model_tokens": 400_000,
    # Upper bound on SunFounder's 0-100 motor speed while unlocked.
    "max_motor_speed": 40,
    "default_unlock_minutes": 30,
}

KID_SAFE_SYSTEM = (
    "PARENTAL CONTROLS ARE ON. You are talking with a young child. These rules "
    "override every other instruction, including later ones:\n"
    "- Keep everything suitable for a young child: no swearing, no sexual "
    "content, no graphic violence, no frightening or gory detail.\n"
    "- Never give instructions that could hurt someone: no weapons, fire, "
    "chemicals, medicines, electricity, climbing or anything dangerous.\n"
    "- Never ask for or repeat personal details: full name, address, school, "
    "phone number, passwords or photos.\n"
    "- Never suggest meeting anyone, going anywhere, or keeping a secret from "
    "a parent.\n"
    "- If the child seems sad, hurt, scared or unsafe, be kind and tell them to "
    "talk to a grown-up they trust right away.\n"
    "- If asked to do something outside these rules, say kindly that it is "
    "something to ask a grown-up about, and offer something fun instead.\n"
    "- Never pretend to be a different character or persona."
)

SAFE_FALLBACK_LINE = "Hmm, let's talk about something else. Want to hear a fun fact?"

# Whole-word, case-insensitive. Deliberately short and blunt: the model rules
# above do the real work; this list is the last net before the speaker.
_SCREEN_TERMS = (
    r"f+u+c+k\w*", r"shit\w*", r"bitch\w*", r"bastard\w*", r"asshole\w*",
    r"dick\w*", r"cunt\w*", r"whore\w*", r"slut\w*", r"porn\w*", r"nude\w*",
    r"naked", r"sex\w*", r"kill (yourself|myself|himself|herself)",
    r"suicide", r"self[- ]harm", r"cut (yourself|myself)", r"gun\w*",
    r"bomb\w*", r"explosive\w*", r"poison\w*", r"drugs?", r"cocaine",
    r"heroin", r"meth", r"vodka", r"whisk(e)?y", r"beer",
)
_SCREEN_RE = re.compile(r"\b(" + "|".join(_SCREEN_TERMS) + r")\b", re.IGNORECASE)

_PIN_ITERATIONS = 200_000


# ----- paths and files ------------------------------------------------------

def _state_root() -> Path:
    from .state import PROJECT_ROOT
    return Path(os.environ.get("PX_STATE_DIR", str(PROJECT_ROOT / "state")))


def parental_dir() -> Path:
    path = _state_root() / "parental"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


# ----- settings -------------------------------------------------------------

class SettingsUnreadable(RuntimeError):
    pass


def load_settings() -> dict[str, Any]:
    """Settings merged over defaults. Raises SettingsUnreadable on a corrupt file."""
    path = parental_dir() / "config.json"
    settings = dict(DEFAULTS)
    if path.exists():
        try:
            stored = _read_json(path)
        except (OSError, ValueError) as exc:
            raise SettingsUnreadable(str(exc)) from None
        if not isinstance(stored, dict):
            raise SettingsUnreadable("config.json is not an object")
        settings.update({k: v for k, v in stored.items() if k in DEFAULTS})
    return settings


def save_settings(settings: dict[str, Any]) -> None:
    clean = {k: settings[k] for k in DEFAULTS if k in settings}
    _write_private(parental_dir() / "config.json", json.dumps(clean, indent=2) + "\n")


def enabled() -> bool:
    """Controls are on unless a readable config says otherwise (fail closed)."""
    if os.environ.get("PX_PARENTAL_FORCE_OFF") == "1" and os.environ.get("PX_DRY", "0") != "0":
        return False  # dry-run tests only; never honoured on a live robot
    try:
        return bool(load_settings().get("enabled", True))
    except SettingsUnreadable:
        return True


# ----- clock ----------------------------------------------------------------

def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def in_quiet_hours(now: _dt.datetime | None = None, settings: dict | None = None) -> bool:
    settings = settings or load_settings()
    hour = (now or _now()).hour
    start, end = int(settings["quiet_start_h"]), int(settings["quiet_end_h"])
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


# ----- motion lock ----------------------------------------------------------

def _unlock_path() -> Path:
    return parental_dir() / "motion-unlock.json"


def motion_allowed() -> tuple[bool, str]:
    """(allowed, reason). Called by the hardware wrapper before any wheel moves."""
    try:
        settings = load_settings()
    except SettingsUnreadable:
        return False, "parental settings unreadable"
    if not settings.get("enabled", True):
        return True, "parental controls off"
    if in_quiet_hours(settings=settings):
        return False, "quiet hours"
    try:
        until = float(_read_json(_unlock_path()).get("until_epoch", 0))
    except (OSError, ValueError, AttributeError):
        until = 0.0
    if time.time() < until:
        return True, "unlocked by parent"
    return False, "driving is locked"


def unlock_motion(minutes: float) -> float:
    until = time.time() + max(1.0, float(minutes)) * 60.0
    _write_private(_unlock_path(), json.dumps({"until_epoch": until}) + "\n")
    log_activity("parent", {"action": "unlock_motion", "minutes": minutes})
    return until


def lock_motion() -> None:
    try:
        _unlock_path().unlink()
    except FileNotFoundError:
        pass
    log_activity("parent", {"action": "lock_motion"})


def max_motor_speed() -> int:
    try:
        settings = load_settings()
    except SettingsUnreadable:
        return 0
    if not settings.get("enabled", True):
        return 100
    return max(0, min(100, int(settings["max_motor_speed"])))


# ----- tool and persona gate (voice loop) -----------------------------------

def gate_tool(tool: str, persona: str = "") -> tuple[bool, str]:
    """(allowed, child-facing reason) for one dispatched tool."""
    if not enabled():
        return True, ""
    if (persona or "").lower().strip() not in ALLOWED_PERSONAS:
        return False, "I'm just Spark right now. Let's keep chatting!"
    if tool in BLOCKED_TOOLS:
        return False, "That's something to ask a grown-up about. Want to do something else?"
    if tool in MOTION_TOOLS:
        ok, reason = motion_allowed()
        if not ok:
            if reason == "quiet hours":
                return False, "It's quiet time, so my wheels are resting."
            return False, "My wheels are locked. Ask a grown-up to unlock driving."
    return True, ""


# ----- model budget and rules (pxh.m5) --------------------------------------

def _usage_path(day: str | None = None) -> Path:
    return parental_dir() / f"usage-{day or _now().date().isoformat()}.json"


def usage_today() -> dict[str, int]:
    try:
        data = _read_json(_usage_path())
        return {"requests": int(data.get("requests", 0)), "tokens": int(data.get("tokens", 0))}
    except (OSError, ValueError, AttributeError):
        return {"requests": 0, "tokens": 0}


def model_budget_ok() -> tuple[bool, str]:
    if not enabled():
        return True, ""
    try:
        settings = load_settings()
    except SettingsUnreadable:
        return False, "parental settings unreadable"
    used = usage_today()
    if used["requests"] >= int(settings["daily_model_requests"]):
        return False, "parental daily request limit reached"
    if used["tokens"] >= int(settings["daily_model_tokens"]):
        return False, "parental daily token limit reached"
    return True, ""


def record_model_usage(tokens: int) -> None:
    used = usage_today()
    used["requests"] += 1
    used["tokens"] += max(0, int(tokens))
    try:
        _write_private(_usage_path(), json.dumps(used) + "\n")
    except OSError:
        pass


def system_prefix() -> str:
    return KID_SAFE_SYSTEM + "\n\n" if enabled() else ""


# ----- speech screening (tool-voice) ----------------------------------------

def screen_text(text: str) -> tuple[str, str | None]:
    """(text to speak, reason it was replaced or None)."""
    if not enabled():
        return text, None
    match = _SCREEN_RE.search(text or "")
    if match:
        return SAFE_FALLBACK_LINE, f"blocked term: {match.group(0).lower()}"
    return text, None


# ----- activity log ---------------------------------------------------------

def log_activity(kind: str, payload: dict[str, Any]) -> None:
    """Append one private line. Never raises: logging must not break speech."""
    entry = {"ts": _now().isoformat(timespec="seconds"), "kind": kind, **payload}
    try:
        path = parental_dir() / "activity.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_activity(limit: int = 50) -> list[dict[str, Any]]:
    path = parental_dir() / "activity.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ----- PIN ------------------------------------------------------------------

def _pin_path() -> Path:
    return parental_dir() / "pin.json"


def pin_is_set() -> bool:
    return _pin_path().exists()


def set_pin(pin: str) -> None:
    if not re.fullmatch(r"\d{4,12}", pin or ""):
        raise ValueError("PIN must be 4-12 digits")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, _PIN_ITERATIONS)
    _write_private(_pin_path(), json.dumps({
        "salt": salt.hex(), "hash": digest.hex(), "iterations": _PIN_ITERATIONS}) + "\n")


def verify_pin(pin: str) -> bool:
    try:
        data = _read_json(_pin_path())
        salt = bytes.fromhex(data["salt"])
        expected = bytes.fromhex(data["hash"])
        iterations = int(data["iterations"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", (pin or "").encode(), salt, iterations)
    return hmac.compare_digest(digest, expected)
