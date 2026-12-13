"""The phone actions both sides share: vibration, torch, speech, battery, shell.

The vibration gate lives here so the page and the bot cannot both buzz the phone in the same
ten seconds, and so the merged program keeps Studio's one-per-10s rule everywhere.
"""

import json
import os
import re
import signal
import subprocess
import threading
import time

from . import logs

BIN_DIR = os.environ.get("PROAI_BIN_DIR", "/data/data/com.termux/files/usr/bin")

VIBRATE_DURATION_MS = 200
VIBRATE_MIN_GAP_SEC = 10
VIBRATE_STATE = [0.0]
VIBRATE_LOCK = threading.Lock()

SH_TIMEOUT = 60
SH_MAX_OUT = 3000


def vibrate_gate(state, now, gap):
    """Pure check: may a vibration start now? Does not mutate state."""
    return now - state[0] >= gap


def _bin(name):
    path = os.path.join(BIN_DIR, name)
    return path if os.path.exists(path) else name


def vibrate(duration_ms=200):
    """Vibrate for a bounded duration, at most once per 10 s. Returns (ok, error)."""
    try:
        duration_ms = max(50, min(1000, int(duration_ms)))
    except (TypeError, ValueError):
        duration_ms = 200
    now = time.time()
    with VIBRATE_LOCK:
        if not vibrate_gate(VIBRATE_STATE, now, VIBRATE_MIN_GAP_SEC):
            return False, "Vibration requested too recently"
        try:
            result = subprocess.run(
                [_bin("termux-vibrate"), "-d", str(duration_ms)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
            )
        except subprocess.TimeoutExpired:
            return False, "Vibrate API timed out"
        except OSError:
            return False, "Vibrate API unavailable"
        if result.returncode:
            return False, "Android did not confirm the vibration request"
        VIBRATE_STATE[0] = now
    return True, None


def torch(action):
    """Torch on/off. Android must confirm silently: any output or a non-zero code is a failure."""
    try:
        result = subprocess.run(
            [_bin("termux-torch"), action],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False, "Torch API timed out"
    except OSError:
        return False, "Torch API unavailable"
    if result.returncode or result.stdout.strip() or result.stderr.strip():
        return False, "Android did not confirm the torch request"
    return True, None


def speak(text):
    """Speak text with the system voice. Returns a result dict shaped like Studio's old one."""
    try:
        r = subprocess.run([_bin("termux-tts-speak"), text], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        return {"ok": r.returncode == 0, "code": r.returncode,
                "stderr": (r.stderr or "")[:300], "spoken_chars": len(text)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout speaking"}
    except OSError:
        return {"ok": False, "error": "termux-tts-speak not installed"}


def notify(title, body):
    """Post one notification through termux-api."""
    try:
        r = subprocess.run([_bin("termux-notification"), "--title", title, "--content", body],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        return {"ok": r.returncode == 0, "code": r.returncode, "stderr": (r.stderr or "")[:300]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout posting notification"}
    except OSError:
        return {"ok": False, "error": "termux-notification not installed"}


def battery():
    try:
        res = subprocess.run([_bin("termux-battery-status")], capture_output=True, text=True, timeout=2.0)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            return {
                "level": data.get("percentage"),
                "temp_c": data.get("temperature"),
                "status": data.get("status"),
            }
    except Exception:
        pass
    return {"level": None, "temp_c": None, "status": "UNKNOWN"}


SECRET_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED-GOOGLE-KEY]"),
    (re.compile(r"sk-[0-9A-Za-z_\-]{20,}"), "[REDACTED-OPENAI-KEY]"),
    (re.compile(r"ghp_[0-9A-Za-z]{20,}"), "[REDACTED-GITHUB-TOKEN]"),
    (re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"), "[REDACTED-BOT-TOKEN]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*)(\S+)"), r"\1[REDACTED]"),
]

_SECRET_LITERALS = []
_SECRET_LOCK = threading.Lock()


def remember_secret(value):
    """Keep a known secret (bot token, passphrase) out of every shell output we show."""
    if not value:
        return
    with _SECRET_LOCK:
        if value not in _SECRET_LITERALS:
            _SECRET_LITERALS.append(value)


def redact(text):
    if not text:
        return ""
    with _SECRET_LOCK:
        literals = list(_SECRET_LITERALS)
    for lit in literals:
        if lit:
            text = text.replace(lit, "[REDACTED]")
    for pat, rep in SECRET_PATTERNS:
        text = pat.sub(rep, text)
    return text


def run_shell(cmd, timeout=SH_TIMEOUT, max_out=SH_MAX_OUT):
    """Run one command as his user, bounded output, hard timeout, secrets redacted.

    Returns (output, exit_code). Used by the bot's /sh and by the page's tool step, so both
    behave the same way.
    """
    try:
        p = subprocess.Popen(
            [os.environ.get("PROAI_SHELL", _bin("bash")), "-lc", cmd],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, start_new_session=True, cwd=os.path.expanduser("~"),
        )
    except Exception as e:
        return "فشل تشغيل الأمر: " + type(e).__name__ + ": " + str(e), -1
    killed = False
    try:
        out, _ = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        killed = True
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            out, _ = p.communicate(timeout=10)
        except Exception:
            out = ""
        rc = -9
    out = redact(out or "").strip()
    if len(out) > max_out:
        out = out[:max_out] + "\n... (اتقص، الإجمالي " + str(len(out)) + " حرف)"
    if killed:
        out = "[انتهت المهلة " + str(timeout) + " ثانية وتم إيقاف الأمر]\n" + out
    return out, rc


def shell_report(cmd):
    """The bot's /sh reply: command echo, output, exit code."""
    if not cmd or not cmd.strip():
        return "اكتب الأمر بعد /sh، مثال: /sh ls ~"
    out, rc = run_shell(cmd)
    logs.log("bot", "shell rc=%s cmd=%s" % (rc, redact(cmd)[:200]))
    return "$ " + redact(cmd) + "\n" + (out if out else "(بدون مخرجات)") + "\n\n[exit code: " + str(rc) + "]"


def camera_photo(camera_id=1, output_path=None):
    """Capture a photo with the requested Termux camera API camera id."""
    if output_path is None:
        import datetime
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = os.path.join(os.path.expanduser("~"), "Pictures", "Studio")
        os.makedirs(folder, exist_ok=True)
        output_path = os.path.join(folder, "studio-photo-%s.jpg" % stamp)
    try:
        result = subprocess.run(
            [_bin("termux-camera-photo"), "-c", str(camera_id), output_path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25,
        )
    except subprocess.TimeoutExpired:
        return False, None, "Camera API timed out"
    except OSError:
        return False, None, "termux-camera-photo not installed"
    if result.returncode or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        return False, None, (result.stderr or "Android did not confirm the photo").strip()[:250]
    return True, output_path, None


_TORCH_STATE = None

def set_torch(action):
    global _TORCH_STATE
    ok, err = torch(action)
    if ok:
        _TORCH_STATE = action
    return ok, err

def torch_state():
    return _TORCH_STATE
