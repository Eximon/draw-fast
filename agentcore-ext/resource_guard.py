"""Resource Guard for AgentCore on Android/Termux.

Reads RAM, load, battery and thermal state and decides whether a heavy job
may start or must be stopped. Works without root; every probe degrades to
None when unavailable, and the decision logic treats unknown values safely.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, asdict
from typing import Optional


@dataclass
class Snapshot:
    ram_free_mb: Optional[int]
    load1: Optional[float]
    battery_pct: Optional[int]
    charging: Optional[bool]
    temp_c: Optional[float]


@dataclass
class Limits:
    min_ram_free_mb: int = 1500      # below this, do not start heavy work
    emergency_ram_mb: int = 600      # below this, stop running heavy work
    max_load1: float = 3.5           # cores=4 on this device
    min_battery_pct: int = 15        # unless charging
    max_temp_c: float = 42.0         # start blocked above this
    emergency_temp_c: float = 46.0   # stop running work above this


def _ram_free_mb() -> Optional[int]:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def _load1() -> Optional[float]:
    try:
        return os.getloadavg()[0]
    except OSError:
        return None


def _battery() -> tuple[Optional[int], Optional[bool]]:
    if not shutil.which("termux-battery-status"):
        return None, None
    try:
        out = subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=8).stdout
        data = json.loads(out)
        charging = data.get("status") in ("CHARGING", "FULL")
        return int(data.get("percentage")), charging
    except (subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
        return None, None


def _temp_c() -> Optional[float]:
    # sysfs is often blocked on Android 14+; fall back to None.
    readings = []
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path) as f:
                readings.append(int(f.read().strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    return max(readings) if readings else None


def snapshot() -> Snapshot:
    battery, charging = _battery()
    return Snapshot(_ram_free_mb(), _load1(), battery, charging, _temp_c())


def may_start(s: Snapshot, lim: Limits = Limits()) -> tuple[bool, str]:
    """Return (allowed, reason). Unknown readings never block on their own."""
    if s.ram_free_mb is not None and s.ram_free_mb < lim.min_ram_free_mb:
        return False, f"low RAM ({s.ram_free_mb} MB free)"
    if s.temp_c is not None and s.temp_c > lim.max_temp_c:
        return False, f"hot ({s.temp_c:.1f} C)"
    if s.battery_pct is not None and s.battery_pct < lim.min_battery_pct and not s.charging:
        return False, f"low battery ({s.battery_pct}%) and not charging"
    if s.load1 is not None and s.load1 > lim.max_load1:
        return False, f"high load ({s.load1:.2f})"
    return True, "ok"


def must_stop(s: Snapshot, lim: Limits = Limits()) -> tuple[bool, str]:
    """True when a running heavy job must be stopped right now."""
    if s.ram_free_mb is not None and s.ram_free_mb < lim.emergency_ram_mb:
        return True, f"RAM critical ({s.ram_free_mb} MB)"
    if s.temp_c is not None and s.temp_c > lim.emergency_temp_c:
        return True, f"overheating ({s.temp_c:.1f} C)"
    return False, "ok"


if __name__ == "__main__":
    s = snapshot()
    print(json.dumps(asdict(s)))
    print(may_start(s))
    print(must_stop(s))
