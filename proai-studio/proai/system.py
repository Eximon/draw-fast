import shutil
"""The glue: one place that knows the three parts and can call them.

Studio is the centre. n8n runs on 127.0.0.1:5678 and OpenClaw's gateway on 127.0.0.1:18789.
This module holds the single description of that map, a health check that reports all three,
the named-action runner the other two call, and the n8n workflow runner the bot uses.

Everything here is loopback only: a configured URL that is not on this machine is refused
rather than called.
"""

import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, actions, config, engine, logs, providers

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")

SYSTEM_DEFAULTS = {
    "studio": {"url": "http://127.0.0.1:8090"},
    "n8n": {
        "url": "http://127.0.0.1:5678",
        "enabled": True,
        "timeout_sec": 120,
        "autostart_on_demand": True,
        "start_command": "N8N_EXPRESSION_ENGINE=legacy n8n start",
        "start_timeout_sec": 60,
        "idle_stop_sec": 600,
        "workflows": {
            "openclaw": {"path": "openclaw", "keywords": ["openclaw", "open claw", "أوبن كلو", "أوبنكلاو"]},
        },
    },
    "openclaw": {"url": "http://127.0.0.1:18789", "enabled": True},
    "api_token": "",
}

RUN_VERBS = ("شغل", "شغّل", "اعمل", "نفذ", "نفّذ", "ابعت", "run", "start", "trigger", "fire")

# The one n8n process Studio may own. Not a resident service: it is started for a call and
# stopped when it goes idle, because the phone does not have the RAM for it to sit there.
N8N_LOG_FILE = os.path.join(config.HOME_DIR, "n8n.log")
N8N_PID_FILE = os.path.join(config.DATA_DIR, "n8n.pid")
N8N_TICK_SEC = int(os.environ.get("PROAI_N8N_TICK", "30"))
N8N_STATE = {"proc": None, "managed": False, "started_at": 0.0, "last_used": 0.0, "pid": None}
_N8N_LOCK = threading.RLock()


def is_loopback_url(url):
    try:
        parsed = urllib.parse.urlparse(url or "")
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTS


def load_system(cfg=None):
    """The system map with defaults filled in. Unknown keys are kept out."""
    cfg = cfg if cfg is not None else config.load_config()
    saved = cfg.get("system") if isinstance(cfg.get("system"), dict) else {}
    out = json.loads(json.dumps(SYSTEM_DEFAULTS))
    for part in ("studio", "n8n", "openclaw"):
        if isinstance(saved.get(part), dict):
            out[part].update(saved[part])
    if isinstance(saved.get("api_token"), str):
        out["api_token"] = saved["api_token"]
    out["n8n"]["workflows"] = _normalise_workflows(out["n8n"].get("workflows"))
    for part in ("studio", "n8n", "openclaw"):
        if not is_loopback_url(out[part].get("url")):
            out[part]["url"] = SYSTEM_DEFAULTS[part]["url"]
    idle_floor = int(os.environ.get("PROAI_N8N_IDLE_MIN", "30"))
    for key, low, high, default in (("timeout_sec", 5, 600, 120),
                                    ("start_timeout_sec", 5, 600, 60),
                                    ("idle_stop_sec", idle_floor, 86400, 600)):
        try:
            out["n8n"][key] = max(low, min(high, int(out["n8n"].get(key) or default)))
        except (TypeError, ValueError):
            out["n8n"][key] = default
    out["n8n"]["autostart_on_demand"] = bool(out["n8n"].get("autostart_on_demand", True))
    if not isinstance(out["n8n"].get("start_command"), str):
        out["n8n"]["start_command"] = SYSTEM_DEFAULTS["n8n"]["start_command"]
    return out


def _normalise_workflows(raw):
    """name -> {path, keywords}. A plain string value is taken as the webhook path."""
    out = {}
    if isinstance(raw, dict):
        for name, val in raw.items():
            if not isinstance(name, str) or not name.strip():
                continue
            if isinstance(val, str):
                out[name.strip()] = {"path": val.strip() or name.strip(), "keywords": []}
            elif isinstance(val, dict):
                path = val.get("path") or name
                kws = val.get("keywords") if isinstance(val.get("keywords"), list) else []
                out[name.strip()] = {"path": str(path).strip() or name.strip(),
                                     "keywords": [str(k).strip() for k in kws if str(k).strip()]}
    return out


def masked_system(sysmap=None):
    sysmap = sysmap or load_system()
    out = json.loads(json.dumps(sysmap))
    out["api_token_set"] = bool(out.pop("api_token", ""))
    return out


# --- reachability ------------------------------------------------------------
def _probe_http(url, path, timeout=1.5):
    target = url.rstrip("/") + path
    try:
        req = urllib.request.Request(target, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, "HTTP %s" % resp.status
    except urllib.error.HTTPError as e:
        # An answer is an answer: the part is up even when it says 401/404.
        return True, "HTTP %s" % e.code
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def _probe_tcp(url, timeout=1.0):
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "port %d open" % port
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def health():
    """Status of the three parts, probed in parallel so the answer stays quick."""
    sysmap = load_system()
    result = {
        "studio": {"up": True, "url": sysmap["studio"]["url"]},
        "engine": {"up": engine.ENGINE.health(), "model": engine.ENGINE.running_model()},
        "n8n": {"up": False, "url": sysmap["n8n"]["url"], "enabled": bool(sysmap["n8n"].get("enabled", True)),
                "managed": _owns_n8n(),
                "autostart_on_demand": bool(sysmap["n8n"].get("autostart_on_demand", True)),
                "idle_stop_sec": sysmap["n8n"].get("idle_stop_sec")},
        "openclaw": {"up": False, "url": sysmap["openclaw"]["url"], "enabled": bool(sysmap["openclaw"].get("enabled", True))},
    }

    def probe_n8n():
        if result["n8n"]["enabled"]:
            up, detail = _probe_http(sysmap["n8n"]["url"], "/healthz")
            result["n8n"].update(up=up, detail=detail)

    def probe_openclaw():
        if result["openclaw"]["enabled"]:
            up, detail = _probe_tcp(sysmap["openclaw"]["url"])
            result["openclaw"].update(up=up, detail=detail)

    threads = [threading.Thread(target=probe_n8n), threading.Thread(target=probe_openclaw)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=4)
    return {
        "ok": True,
        "version": __version__,
        "parts": result,
        "time": int(time.time()),
    }


# --- n8n process lifecycle ---------------------------------------------------
def n8n_up():
    return _probe_http(load_system()["n8n"]["url"], "/healthz", timeout=1.5)[0]


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _read_pidfile():
    try:
        with open(N8N_PID_FILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_pidfile(pid):
    try:
        with open(N8N_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except OSError:
        pass


def _clear_pidfile():
    try:
        os.unlink(N8N_PID_FILE)
    except OSError:
        pass


def _other_n8n_processes():
    """Pids of a copy started with the same command we would use, so a second one is never launched.

    The match is the configured start command, not the word "n8n": a shell that merely mentions
    n8n, or an unrelated process called sleep, must not stop Studio from starting it.
    """
    command = (load_system()["n8n"].get("start_command") or "").strip()
    if not command:
        return []
    try:
        out = subprocess.run(["pgrep", "-f", "--", re.escape(command)],
                             capture_output=True, text=True).stdout.split()
    except OSError:
        return []
    mine = {os.getpid(), N8N_STATE.get("pid")}
    return [int(p) for p in out if p.isdigit() and int(p) not in mine]


def _wait_ready(timeout):
    deadline = time.time() + max(1, timeout)
    while time.time() < deadline:
        if n8n_up():
            return True
        time.sleep(0.5)
    return n8n_up()


def _owns_n8n():
    """True only while the process Studio started is still alive."""
    if not N8N_STATE.get("managed"):
        return False
    proc = N8N_STATE.get("proc")
    if proc is not None:
        return proc.poll() is None
    return _pid_alive(N8N_STATE.get("pid"))


def ensure_running():
    """Make sure one n8n answers on its port. Returns (ok, state, message).

    state: already | started | disabled | off | timeout | error
    """
    with _N8N_LOCK:
        sysmap = load_system()
        n8n = sysmap["n8n"]
        if not n8n.get("enabled", True):
            return False, "disabled", "n8n متوقف في الإعدادات."
        if n8n_up():
            if not _owns_n8n():
                # Whatever answers now is not the copy we started, so it is not ours to stop.
                N8N_STATE.update(proc=None, managed=False, pid=None)
            N8N_STATE["last_used"] = time.time()
            return True, "already", "n8n شغال."

        # A copy we started earlier, or a leftover from a previous Studio run, may still be
        # booting. Adopt it and wait instead of launching a second one.
        pid = N8N_STATE.get("pid") or _read_pidfile()
        if _pid_alive(pid):
            N8N_STATE["pid"] = pid
            N8N_STATE["managed"] = True
            N8N_STATE["last_used"] = time.time()
            if _wait_ready(n8n.get("start_timeout_sec", 60)):
                return True, "already", "n8n كان بيقوم فعلاً."
            return False, "timeout", ("فيه n8n شغال (pid %s) بس مش بيرد على البورت %s. "
                                      "بص على ~/n8n.log." % (pid, n8n["url"]))

        if _other_n8n_processes():
            if _wait_ready(n8n.get("start_timeout_sec", 60)):
                N8N_STATE["managed"] = False
                N8N_STATE["last_used"] = time.time()
                return True, "already", "n8n شغال."
            return False, "timeout", ("فيه عملية n8n شغالة بس مش بتسمع على %s، ومش هشغّل نسخة تانية. "
                                      "بص على ~/n8n.log." % n8n["url"])

        if not n8n.get("autostart_on_demand", True):
            return False, "off", "n8n مش شغال، والتشغيل عند الطلب مقفول في الإعدادات."

        command = (n8n.get("start_command") or "").strip()
        if not command:
            return False, "error", "مفيش start_command في الإعدادات."

        env = os.environ.copy()
        env.setdefault("N8N_EXPRESSION_ENGINE", "legacy")
        try:
            logf = open(N8N_LOG_FILE, "a", encoding="utf-8")
            proc = subprocess.Popen(
                [os.environ.get("PROAI_SHELL") or shutil.which("bash") or "/data/data/com.termux/files/usr/bin/bash", "-lc", command],
                stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=config.HOME_DIR, env=env,
            )
        except OSError as e:
            logs.log("system", "n8n start failed: %s: %s" % (type(e).__name__, e))
            return False, "error", "مش قادر أشغّل n8n: %s" % e

        N8N_STATE.update(proc=proc, managed=True, pid=proc.pid,
                         started_at=time.time(), last_used=time.time())
        _write_pidfile(proc.pid)
        logs.log("system", "n8n started on demand: pid %d (%s)" % (proc.pid, command))

        timeout = n8n.get("start_timeout_sec", 60)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if n8n_up():
                logs.log("system", "n8n answered after %.1fs" % (time.time() - N8N_STATE["started_at"]))
                return True, "started", "n8n قام خلاص."
            if proc.poll() is not None:
                tail = _log_tail()
                rc = proc.returncode
                _forget()
                logs.log("system", "n8n exited before it answered (rc %s)" % rc)
                if rc == 127:
                    return False, "error", ("الأمر اللي في start_command مش موجود على الجهاز:\n%s"
                                            % command)
                return False, "error", ("n8n خرج قبل ما يرد (كود %s).\n%s" % (rc, tail))
            time.sleep(0.5)

        tail = _log_tail()
        logs.log("system", "n8n did not answer within %ss" % timeout)
        stop_n8n("start timeout")
        return False, "timeout", ("n8n ماردش خلال %s ثانية، فقفلته. جرب تاني أو شوف ~/n8n.log.\n%s"
                                  % (timeout, tail))


def _log_tail(lines=6):
    try:
        with open(N8N_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            tail = f.readlines()[-lines:]
        return "".join(tail).strip()[-600:]
    except OSError:
        return ""


def _forget():
    N8N_STATE.update(proc=None, managed=False, pid=None)
    _clear_pidfile()


def stop_n8n(reason="idle"):
    """Stop the n8n Studio started. A copy it did not start is left alone."""
    with _N8N_LOCK:
        proc = N8N_STATE.get("proc")
        pid = N8N_STATE.get("pid")
        if not _owns_n8n() or not (proc or pid):
            _forget()
            return False
        target = proc.pid if proc is not None else int(pid)
        idle = time.time() - (N8N_STATE.get("last_used") or time.time())
        for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
            try:
                os.killpg(os.getpgid(target), sig)
            except OSError:
                try:
                    os.kill(target, sig)
                except OSError:
                    break
            deadline = time.time() + wait
            while time.time() < deadline:
                if proc is not None:
                    proc.poll()  # reap the wrapper so it does not linger as a zombie
                if not n8n_up():
                    break
                time.sleep(0.2)
            if not n8n_up():
                break
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        _forget()
        if reason == "idle":
            logs.log("system", "n8n stopped (idle) after %ds idle" % int(idle))
        else:
            logs.log("system", "n8n stopped (%s)" % reason)
        return True


def n8n_watchdog_loop():
    """One rule: if Studio started n8n and nobody has called it for the idle window, stop it."""
    while True:
        time.sleep(N8N_TICK_SEC)
        try:
            n8n = load_system()["n8n"]
            with _N8N_LOCK:
                if not N8N_STATE.get("managed"):
                    continue
                proc = N8N_STATE.get("proc")
                if proc is not None and proc.poll() is not None:
                    _forget()
                    continue
                idle = int(n8n.get("idle_stop_sec") or 600)
                if time.time() - (N8N_STATE.get("last_used") or time.time()) >= idle:
                    stop_n8n("idle")
        except Exception as e:
            logs.log("system", "n8n watchdog error: %s: %s" % (type(e).__name__, e))


# --- n8n ---------------------------------------------------------------------
def run_workflow(name, payload=None):
    """POST a configured n8n webhook and return its answer as text. Returns (ok, text)."""
    sysmap = load_system()
    if not sysmap["n8n"].get("enabled", True):
        return False, "n8n متوقف في الإعدادات."
    workflows = sysmap["n8n"]["workflows"]
    if not workflows:
        return False, "مفيش أي workflow متسجل في الإعدادات."
    key = (name or "").strip()
    if key not in workflows:
        lower = {k.lower(): k for k in workflows}
        key = lower.get(key.lower(), "")
    if not key:
        return False, "الـworkflow مش معروف. المتاح: " + ", ".join(sorted(workflows))
    ok, state, message = ensure_running()
    if not ok:
        return False, message
    path = workflows[key]["path"]
    url = sysmap["n8n"]["url"].rstrip("/") + "/webhook/" + urllib.parse.quote(path.lstrip("/"))
    body = {"source": "proai-studio", "workflow": key, "payload": payload if payload is not None else {}}
    try:
        req = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=sysmap["n8n"]["timeout_sec"]) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")[:800]
        N8N_STATE["last_used"] = time.time()
        logs.log("system", "n8n %s -> HTTP %s" % (key, e.code))
        return False, "n8n رد بخطأ %s:\n%s" % (e.code, raw or "(بدون تفاصيل)")
    except Exception as e:
        N8N_STATE["last_used"] = time.time()
        logs.log("system", "n8n %s -> %s: %s" % (key, type(e).__name__, e))
        return False, "مش قادر أوصل n8n على %s (%s). اتأكد إنه شغال." % (sysmap["n8n"]["url"], type(e).__name__)
    N8N_STATE["last_used"] = time.time()
    logs.log("system", "n8n %s -> HTTP %s (%d bytes)" % (key, status, len(raw)))
    return True, _format_result(raw)


def _format_result(raw):
    text = (raw or "").strip()
    if not text:
        return "(n8n رجع رد فاضي)"
    try:
        obj = json.loads(text)
        text = json.dumps(obj, ensure_ascii=False, indent=2)
    except Exception:
        pass
    if len(text) > 3000:
        text = text[:3000] + "\n... (اتقص)"
    return text


def find_workflow_for_text(text):
    """Which configured workflow, if any, this message is asking to run."""
    msg = (text or "").strip()
    if not msg:
        return None
    low = msg.lower()
    wants_action = any(v in low for v in RUN_VERBS)
    for name, meta in load_system()["n8n"]["workflows"].items():
        for kw in meta["keywords"]:
            k = kw.lower()
            if not k:
                continue
            if low == k or (wants_action and k in low):
                return name
    return None


# --- named actions the other two call ---------------------------------------
def list_actions():
    return sorted(ACTION_NAMES)


ACTION_NAMES = (
    "ping", "health", "telemetry", "models", "model.start", "model.stop",
    "chat", "vibrate", "torch", "tts", "notify", "workflows", "n8n.run", "n8n.up", "n8n.down",
)


class ActionError(Exception):
    def __init__(self, message, status=400):
        Exception.__init__(self, message)
        self.message = message
        self.status = status


def _require(args, key, kind=str, allow_empty=False):
    value = args.get(key)
    if not isinstance(value, kind):
        raise ActionError("Expected '%s' as %s" % (key, kind.__name__))
    if kind is str:
        value = value.strip()
        if not value and not allow_empty:
            raise ActionError("'%s' cannot be empty" % key)
    return value


def run_action(name, args=None):
    """Run one named action. Returns a JSON-able result. Raises ActionError on bad input."""
    args = args if isinstance(args, dict) else {}
    if name not in ACTION_NAMES:
        raise ActionError("Unknown action: %s" % name, 404)

    if name == "ping":
        return {"pong": True, "time": int(time.time())}
    if name == "health":
        return health()
    if name == "telemetry":
        from . import web
        return {
            "ai_online": engine.ENGINE.health(),
            "active_model": engine.ENGINE.running_model(),
            "battery": actions.battery(),
            **web.read_meminfo(),
            **web.read_storage(),
        }
    if name == "models":
        return {"models": engine.discover_models()}
    if name == "model.start":
        path = _require(args, "path")
        if path not in {m["path"] for m in engine.discover_models()}:
            raise ActionError("Model not found in allowed paths", 404)
        cfg = config.load_config()
        ok, reason = engine.ENGINE.start(path, ctx=cfg.get("ctx_size"), threads=cfg.get("threads"),
                                         ngl=cfg.get("gpu_layers", 0), wait_seconds=0)
        if reason == "missing_binary":
            raise ActionError("llama-server binary missing", 503)
        return {"status": "already_running" if reason == "already" else "starting",
                "model": path.rsplit("/", 1)[-1]}
    if name == "model.stop":
        engine.ENGINE.stop("api action")
        return {"status": "stopped"}
    if name == "chat":
        prompt = _require(args, "prompt")
        provider = args.get("provider")
        if provider is not None and provider not in ("local", "gemini", "openai", "openrouter"):
            raise ActionError("Unsupported provider")
        try:
            text = providers.ask_text(prompt, provider=provider,
                                      system_prompt=args.get("system") if isinstance(args.get("system"), str) else None)
        except Exception as e:
            raise ActionError(str(e) or type(e).__name__, 502)
        return {"text": text}
    if name == "vibrate":
        ok, err = actions.vibrate()
        if not ok:
            raise ActionError(err, 429 if err == "Vibration requested too recently" else 503)
        return {"ok": True}
    if name == "torch":
        action = _require(args, "action")
        if action not in ("on", "off"):
            raise ActionError("Torch action must be 'on' or 'off'")
        ok, err = actions.torch(action)
        if not ok:
            raise ActionError(err, 503)
        return {"ok": True, "action": action}
    if name == "notify":
        title = _require(args, "title")
        body = _require(args, "body")
        result = actions.notify(title[:80], body[:400])
        if not result.get("ok"):
            raise ActionError(result.get("error") or "notification failed", 503)
        return result
    if name == "tts":
        text = _require(args, "text")
        if len(text) > 2000:
            text = text[:2000]
        result = actions.speak(text)
        if not result.get("ok"):
            raise ActionError(result.get("error") or "speech failed", 503)
        return result
    if name == "workflows":
        sysmap = load_system()
        return {"workflows": {k: v["path"] for k, v in sysmap["n8n"]["workflows"].items()},
                "n8n_url": sysmap["n8n"]["url"], "enabled": bool(sysmap["n8n"].get("enabled", True)),
                "up": n8n_up(), "managed": bool(N8N_STATE["managed"])}
    if name == "n8n.up":
        ok, state, message = ensure_running()
        if not ok:
            raise ActionError(message, 503 if state == "timeout" else 400)
        return {"state": state, "message": message, "up": n8n_up()}
    if name == "n8n.down":
        stopped = stop_n8n("api")
        return {"stopped": stopped, "up": n8n_up()}
    if name == "n8n.run":
        workflow = _require(args, "workflow")
        payload = args.get("payload")
        if payload is not None and not isinstance(payload, (dict, list, str, int, float, bool)):
            raise ActionError("payload must be JSON data")
        known = load_system()["n8n"]["workflows"]
        if workflow not in known and workflow.lower() not in {k.lower() for k in known}:
            raise ActionError("Unknown workflow: %s (available: %s)"
                              % (workflow, ", ".join(sorted(known)) or "none"), 404)
        ok, text = run_workflow(workflow, payload)
        if not ok:
            raise ActionError(text, 502)
        return {"workflow": workflow, "result": text}

    raise ActionError("Unknown action: %s" % name, 404)


def clean_system_update(incoming):
    """Validate a system block from the API before it is saved. Raises ValueError on bad input."""
    if not isinstance(incoming, dict):
        raise ValueError("system must be an object")
    clean = {}
    for part in ("studio", "n8n", "openclaw"):
        if part not in incoming:
            continue
        block = incoming[part]
        if not isinstance(block, dict):
            raise ValueError("%s must be an object" % part)
        out = {}
        if "url" in block:
            if not isinstance(block["url"], str) or not is_loopback_url(block["url"]):
                raise ValueError("%s.url must be a loopback http URL" % part)
            out["url"] = block["url"].strip()
        if "enabled" in block:
            out["enabled"] = bool(block["enabled"])
        if part == "n8n":
            for key, low, high in (("start_timeout_sec", 5, 600), ("idle_stop_sec", 30, 86400)):
                if key in block:
                    try:
                        out[key] = max(low, min(high, int(block[key])))
                    except (TypeError, ValueError):
                        raise ValueError("n8n.%s must be a number" % key)
            if "autostart_on_demand" in block:
                out["autostart_on_demand"] = bool(block["autostart_on_demand"])
            if "start_command" in block:
                if not isinstance(block["start_command"], str) or "\x00" in block["start_command"]:
                    raise ValueError("n8n.start_command must be text")
                if len(block["start_command"]) > 500:
                    raise ValueError("n8n.start_command is too long")
                out["start_command"] = block["start_command"].strip()
            if "timeout_sec" in block:
                try:
                    out["timeout_sec"] = max(5, min(600, int(block["timeout_sec"])))
                except (TypeError, ValueError):
                    raise ValueError("n8n.timeout_sec must be a number")
            if "workflows" in block:
                if not isinstance(block["workflows"], dict):
                    raise ValueError("n8n.workflows must be an object")
                wf = {}
                for name, val in block["workflows"].items():
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("workflow names must be text")
                    if isinstance(val, str):
                        wf[name.strip()] = {"path": val.strip() or name.strip(), "keywords": []}
                    elif isinstance(val, dict):
                        path = val.get("path") or name
                        kws = val.get("keywords") if isinstance(val.get("keywords"), list) else []
                        wf[name.strip()] = {"path": str(path).strip(), "keywords": [str(k) for k in kws]}
                    else:
                        raise ValueError("workflow %s must be a path or an object" % name)
                out["workflows"] = wf
        clean[part] = out
    if "api_token" in incoming:
        if not isinstance(incoming["api_token"], str):
            raise ValueError("api_token must be text")
        clean["api_token"] = incoming["api_token"].strip()
    return clean
