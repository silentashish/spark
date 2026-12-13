"""Safety wrapper around SunFounder's `picarx`, for this car's servo mounting.

Spark calls stock ``Picarx()`` everywhere. On this car that is unsafe as-is:

- The camera servos are wired swapped: tilt on P0, pan on P1 (SunFounder
  expects pan on P0). See picar-x ADR-010.
- The tilt horn sits about 65 degrees off zero, so SunFounder's degree mapping
  (500-2500 us for -90..90) puts "level" in the wrong place and can drive the
  bracket past its stops.
- Steering's measured travel is narrower than SunFounder's +/-30 degrees.

This package is put ahead of SunFounder's on ``PYTHONPATH`` by ``bin/px-env``
(only when ``PX_PICARX_SHIM=1``). It loads the real package by path, then:

1. passes the correct servo pins;
2. replaces each servo setter with one built on the *measured* microsecond
   calibration, clamped inside each measured window, so no caller can command
   a pulse past a stop;
3. wraps every servo so even a direct ``.angle()`` call is clamped;
4. gates the wheels on parental controls and caps their speed.

Calibration source: picar-x docs/01-hardware-inventory.md (2026-12-06/07).
Re-measure and edit ``SERVOS`` if a horn or cable is ever moved.
"""
from __future__ import annotations

import getpass
import importlib.util
import os
import sys
import types
from pathlib import Path

US_PER_DEG = 2000.0 / 180.0
MARGIN_US = 20.0

# Logical sign conventions (Spark's): negative steer/pan = LEFT, positive tilt = UP.
# Observed on this car (2026-12-13): higher microseconds is LEFT for pan, DOWN
# for tilt, and RIGHT for steering. Pan and tilt use us = centre - deg * US_PER_DEG;
# steering is mapped per side in set_dir_servo_angle.
SERVOS = {
    "pan":   {"pin": "P1", "centre": 1575.0, "lo":  800.0, "hi": 2150.0},
    "tilt":  {"pin": "P0", "centre": 2225.0, "lo": 1625.0, "hi": 2425.0},
    "steer": {"pin": "P2", "centre": 1500.0, "lo": 1310.0, "hi": 1710.0},
}
STEER_LOGICAL_MAX = 30.0   # SunFounder's DIR_MAX; mapped onto the measured travel


def _load_real():
    root = Path(os.environ.get("PX_SUNFOUNDER_PICARX",
                               str(Path.home() / "src" / "picar-x"))) / "picarx"
    name = "_sunfounder_picarx"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, root / "__init__.py", submodule_search_locations=[str(root)])
    if spec is None or spec.loader is None:
        raise ImportError(f"SunFounder picarx not found under {root}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_real_pkg = _load_real()
_real = sys.modules["_sunfounder_picarx.picarx"]

# `os.getlogin()` raises under systemd (no controlling terminal); SunFounder
# calls it to own its config file. Give that module a fallback.
_os_proxy = types.ModuleType("os_proxy")
_os_proxy.__dict__.update(os.__dict__)


def _getlogin() -> str:
    try:
        return os.getlogin()
    except OSError:
        return getpass.getuser()


_os_proxy.getlogin = _getlogin
_real.os = _os_proxy

_RealServo = _real.Servo
_PIN_TO_AXIS = {cfg["pin"]: axis for axis, cfg in SERVOS.items()}


def _clamp_us(axis: str, us: float) -> float:
    cfg = SERVOS[axis]
    return max(cfg["lo"] + MARGIN_US, min(cfg["hi"] - MARGIN_US, float(us)))


class SafeServo(_RealServo):
    """A robot_hat Servo whose output can never leave its measured window."""

    def __init__(self, channel, *args, **kwargs):
        super().__init__(channel, *args, **kwargs)
        self._axis = _PIN_TO_AXIS.get(str(channel))

    def pulse_width_time(self, pulse_width_time):
        if self._axis:
            pulse_width_time = _clamp_us(self._axis, pulse_width_time)
        return super().pulse_width_time(pulse_width_time)


# Picarx.__init__ looks `Servo` up in its module globals at call time.
_real.Servo = SafeServo


def _parental():
    try:
        from pxh import parental
        return parental
    except Exception:  # noqa: BLE001 - no pxh means no controls: lock the wheels
        return None


class MotionLocked(PermissionError):
    pass


class Picarx(_real.Picarx):
    def __init__(self, servo_pins=None, *args, config=None, **kwargs):
        servo_pins = servo_pins or [SERVOS["pan"]["pin"], SERVOS["tilt"]["pin"],
                                    SERVOS["steer"]["pin"]]
        config = config or os.environ.get("PX_CONFIG") or str(
            Path.home() / ".config" / "picar-x" / "picar-x.conf")
        _ensure_config(config)
        super().__init__(servo_pins, *args, config=config, **kwargs)
        self.dir_current_angle = 0
        self.set_dir_servo_angle(0)
        self.set_cam_pan_angle(0)
        self.set_cam_tilt_angle(0)

    # --- servos: measured microseconds, never SunFounder's degree mapping ---

    def _write(self, servo, axis: str, us: float) -> None:
        servo.pulse_width_time(_clamp_us(axis, us))

    def set_dir_servo_angle(self, value):
        value = max(-STEER_LOGICAL_MAX, min(STEER_LOGICAL_MAX, float(value)))
        self.dir_current_angle = value
        cfg = SERVOS["steer"]
        # Map +/-30 logical onto the measured travel on each side, so a
        # half-turn command is still half of what the linkage allows.
        # Steering sense observed on the car 2026-12-13: higher us = RIGHT
        # (the picar-x notes said LEFT; the observation wins).
        if value < 0:   # left = lower us
            span = cfg["centre"] - (cfg["lo"] + MARGIN_US)
        else:
            span = (cfg["hi"] - MARGIN_US) - cfg["centre"]
        self._write(self.dir_servo_pin, "steer",
                    cfg["centre"] + value / STEER_LOGICAL_MAX * span)

    def set_cam_pan_angle(self, value):
        value = max(self.CAM_PAN_MIN, min(self.CAM_PAN_MAX, float(value)))
        self._write(self.cam_pan, "pan", SERVOS["pan"]["centre"] - value * US_PER_DEG)

    def set_cam_tilt_angle(self, value):
        value = max(self.CAM_TILT_MIN, min(self.CAM_TILT_MAX, float(value)))
        self._write(self.cam_tilt, "tilt", SERVOS["tilt"]["centre"] - value * US_PER_DEG)

    # Calibration writes would store SunFounder-style offsets we do not use.
    def dir_servo_calibrate(self, value):
        raise RuntimeError("servo calibration is fixed in hwshim/picarx (measured us)")

    cam_pan_servo_calibrate = dir_servo_calibrate
    cam_tilt_servo_calibrate = dir_servo_calibrate

    # --- wheels: parental gate and speed cap --------------------------------

    def set_motor_speed(self, motor, speed):
        if speed:
            parental = _parental()
            if parental is None:
                allowed, reason, cap = False, "parental controls unavailable", 0
            else:
                allowed, reason = parental.motion_allowed()
                cap = parental.max_motor_speed()
            if not allowed:
                self.stop()
                if parental is not None:
                    parental.log_activity("blocked", {"what": "motor", "reason": reason})
                raise MotionLocked(f"motion blocked by parental controls: {reason}")
            speed = max(-cap, min(cap, speed))
        return super().set_motor_speed(motor, speed)


def _ensure_config(path: str) -> None:
    """SunFounder's fileDB shells out to `sudo chmod/chown` when it creates the
    file. Create it ourselves so that never runs, with neutral offsets: the
    setters above use measured microseconds, not these values."""
    p = Path(path)
    if p.exists():
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "# Written by hwshim/picarx. Servo offsets unused: see SERVOS in the wrapper.\n"
        "picarx_dir_servo = 0\npicarx_cam_pan_servo = 0\npicarx_cam_tilt_servo = 0\n"
        "picarx_dir_motor = [1, 1]\n", encoding="utf-8")


__version__ = getattr(_real_pkg, "__version__", "unknown")
__all__ = ["Picarx", "MotionLocked", "SafeServo", "SERVOS"]
