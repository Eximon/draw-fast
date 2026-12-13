"""One engine manager for the whole program.

Studio and the bot used to spawn their own llama-server on 127.0.0.1:8088 and each killed
"llama-server" when switching models, so one side could kill the other's engine mid-answer.
Now there is one port, one model pointer, one kill path, one idle clock, and model loads are
serialized because the phone only has room for one model at a time.
"""

import os
import shutil
import subprocess
import threading
import time
import urllib.request

from . import config, logs

BIN_DIR = os.environ.get("PROAI_BIN_DIR", "/data/data/com.termux/files/usr/bin")
LLAMA_PORT = int(os.environ.get("PROAI_LLAMA_PORT", "8088"))
LLAMA_URL = "http://127.0.0.1:%d" % LLAMA_PORT
IDLE_TIMEOUT_SEC = int(os.environ.get("PROAI_IDLE_TIMEOUT", "600"))
WATCHDOG_TICK_SEC = int(os.environ.get("PROAI_WATCHDOG_TICK", "30"))
LLAMA_LOG = os.path.join(config.HOME_DIR, "proai-llama.log")

# One engine, one set of numbers: the settings file decides, and 4096/6 is what the bot has been
# running today, so neither side gets a smaller context than it had.
CTX_DEFAULT = 4096
THREADS_DEFAULT = 6

MODEL_DIRS = [
    os.path.join(config.HOME_DIR, "models"),
    os.path.join(config.HOME_DIR, "storage", "downloads", "Model"),
    os.path.join(config.HOME_DIR, "storage", "downloads"),
    "/storage/emulated/0/Download/Model",
    "/storage/emulated/0/Download",
    "/storage/emulated/0/Documents",
]


def discover_models():
    """Scan Termux and phone storage folders for .gguf models. One implementation, both sides."""
    seen_real = set()
    models = []
    for d in MODEL_DIRS:
        if not os.path.isdir(d):
            continue
        try:
            for entry in sorted(os.listdir(d)):
                if not entry.lower().endswith(".gguf"):
                    continue
                if "mmproj" in entry.lower():
                    continue
                full = os.path.join(d, entry)
                real = os.path.realpath(full)
                if not os.path.isfile(real) or real in seen_real or entry.lower() in seen_real:
                    continue
                seen_real.add(real)
                seen_real.add(entry.lower())
                size_gb = round(os.path.getsize(real) / (1024**3), 2)
                models.append({
                    "name": entry,
                    "path": real,
                    "size_gb": size_gb,
                    "source": "Termux" if d.startswith(config.HOME_DIR) else "Phone Storage",
                })
        except OSError:
            continue
    return models


def _llama_bin():
    for cand in (shutil.which("llama-server"),
                 os.path.join(BIN_DIR, "llama-server"),
                 os.path.join(config.HOME_DIR, "llama.cpp", "build", "bin", "llama-server")):
        if cand and os.path.exists(cand):
            return cand
    return None


def _pkill(pattern_args):
    try:
        subprocess.run(["pkill"] + pattern_args, capture_output=True)
    except OSError:
        pass


class Engine(object):
    def __init__(self):
        self._lock = threading.RLock()
        self.active_model = None      # full path of the model we started
        self.last_activity = time.time()
        self.inflight = 0
        self._proc = None
        self._started_at = None

    # --- state -----------------------------------------------------------
    def health(self):
        try:
            req = urllib.request.Request("%s/health" % LLAMA_URL, method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def running_model(self):
        """Name of the model the engine is serving, for the page and /status."""
        if self.active_model:
            return os.path.basename(self.active_model)
        try:
            req = urllib.request.Request("%s/v1/models" % LLAMA_URL, method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = __import__("json").loads(resp.read().decode("utf-8"))
            items = data.get("data") or []
            if items:
                return os.path.basename(items[0].get("id", "Running"))
        except Exception:
            pass
        return None

    def touch(self):
        self.last_activity = time.time()

    def begin_request(self):
        """Mark work in flight so the idle watchdog can never stop the engine mid-answer."""
        with self._lock:
            self.inflight += 1
            self.touch()

    def end_request(self):
        with self._lock:
            self.inflight = max(0, self.inflight - 1)
            self.touch()

    # --- control ---------------------------------------------------------
    def stop(self, reason="requested"):
        with self._lock:
            was = self.active_model
            self._kill()
            self.active_model = None
            if was:
                logs.log("engine", "stopped %s (%s)" % (os.path.basename(was), reason))
            return was

    def _kill(self):
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        # A stray engine from an older launch (before the merge, or a crashed run) still holds
        # the port, so clear those too. Both programs did this; now it happens in one place.
        _pkill(["-x", "llama-server"])
        _pkill(["-f", "llama-server.*%d" % LLAMA_PORT])
        for _ in range(15):
            if not self.health():
                break
            time.sleep(0.3)

    def start(self, model_path, ctx=None, threads=None, ngl=None, wait_seconds=0):
        """Start (or reuse) the engine for this model.

        Returns (ok, reason) where reason is one of: "already", "started", "not_ready",
        "missing_binary".
        """
        with self._lock:
            if self.health() and self.active_model == model_path:
                self.touch()
                return True, "already"

            self._kill()
            llama_bin = _llama_bin()
            if not llama_bin:
                self.active_model = None
                return False, "missing_binary"

            cfg = config.load_config()
            ctx = int(ctx or cfg.get("ctx_size") or CTX_DEFAULT)
            threads = int(threads or cfg.get("threads") or THREADS_DEFAULT)
            ngl = int(ngl if ngl is not None else cfg.get("gpu_layers") or 0)

            env = os.environ.copy()
            env.update({
                "HOME": config.HOME_DIR,
                "PREFIX": "/data/data/com.termux/files/usr",
                "TMPDIR": "/data/data/com.termux/files/usr/tmp",
                "LD_LIBRARY_PATH": "/data/data/com.termux/files/usr/lib",
            })
            args = [
                llama_bin,
                "-m", model_path,
                "--host", "127.0.0.1",
                "--port", str(LLAMA_PORT),
                "-c", str(ctx),
                "-t", str(threads),
                "-ngl", str(ngl),
                "-fa", "on",
                "-ctk", "q8_0",
                "-ctv", "q8_0",
                "-np", "1",
                "--reasoning-budget", "0",
                "--jinja",
            ]
            with open(LLAMA_LOG, "a", encoding="utf-8") as log_file:
                self._proc = subprocess.Popen(
                    args, stdout=log_file, stderr=subprocess.STDOUT, env=env,
                    start_new_session=True,
                )
            self.active_model = model_path
            self._started_at = time.time()
            self.touch()
            logs.log("engine", "started %s ctx=%s threads=%s ngl=%s" %
                     (os.path.basename(model_path), ctx, threads, ngl))

            if wait_seconds:
                deadline = time.time() + wait_seconds
                while time.time() < deadline:
                    if self.health():
                        return True, "started"
                    time.sleep(1.0)
                return False, "not_ready"
            return True, "started"

    # --- idle policy -----------------------------------------------------
    def watchdog_loop(self):
        """One idle policy: stop the engine only when nothing on either side is using it."""
        while True:
            time.sleep(WATCHDOG_TICK_SEC)
            try:
                with self._lock:
                    if not self.active_model or self.inflight:
                        continue
                    if time.time() - self.last_activity <= IDLE_TIMEOUT_SEC:
                        continue
                    if self.health():
                        self._kill()
                        logs.log("engine", "idle stop after %ss" % IDLE_TIMEOUT_SEC)
                    self.active_model = None
            except Exception as e:
                logs.log("engine", "watchdog error: %s: %s" % (type(e).__name__, e))


ENGINE = Engine()
