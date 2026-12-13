"""The Studio page and its HTTP API, as one part of the merged program.

Every route, status code and reply shape is the one the page already uses. The page's tool step
calls /api/exec, which the old server never had (it answered 404), so the agent loop in the page
could never run a command; that route now exists and runs the same bounded runner as the bot.
"""

import hashlib
import hmac
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import uuid

from . import __version__, actions, config, engine, logs, providers, system, device_tools, core

HOST = os.environ.get("PROAI_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("PROAI_WEB_PORT", "8090"))

BASE_DIR = config.PROJECT_DIR
DATA_DIR = config.DATA_DIR
APK_HANDOFF_LOCK = threading.Lock()
APK_BUILD_LOCK = threading.Lock()

TTS_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>متحول النصوص لصوت - ProAI</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; background:#0b0b0f; color:#e8e8f0;
         font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; display:flex; flex-direction:column; }
  header { padding:14px 18px; display:flex; align-items:center; gap:12px; border-bottom:1px solid #1d1d28; }
  header a { color:#8ab4f8; text-decoration:none; font-size:14px; }
  h1 { font-size:17px; margin:0; font-weight:600; }
  main { flex:1; display:flex; flex-direction:column; padding:18px; gap:14px; }
  textarea { flex:1; min-height:160px; width:100%; resize:vertical; padding:14px; font-size:16px; line-height:1.6;
             background:#15151d; color:#e8e8f0; border:1px solid #26263a; border-radius:16px; outline:none; }
  textarea:focus { border-color:#5b6ef5; box-shadow:0 0 0 3px rgba(91,110,245,.18); }
  .row { display:flex; gap:10px; }
  button { flex:1; padding:14px 18px; font-size:16px; font-weight:600; color:#fff; cursor:pointer;
           border:0; border-radius:999px; background:linear-gradient(135deg,#5b6ef5,#9b5bf5); }
  button:disabled { opacity:.55; cursor:default; }
  #status { font-size:14px; min-height:20px; color:#9aa0b4; }
  #status.ok { color:#4ade80; }
  #status.err { color:#f87171; }
</style>
</head>
<body>
<header><a href="/">&larr; رجوع</a><h1>متحول النصوص لصوت</h1></header>
<main>
  <textarea id="t" placeholder="اكتب النص هنا..."></textarea>
  <div class="row"><button id="go">تحويل ونطق</button></div>
  <div id="status"></div>
</main>
<script>
var btn=document.getElementById('go'), ta=document.getElementById('t'), st=document.getElementById('status');
btn.onclick=function(){
  var text=ta.value.trim();
  if(!text){ st.className='err'; st.textContent='اكتب نصا اولا'; return; }
  btn.disabled=true; st.className=''; st.textContent='جاري النطق...';
  fetch('/api/tts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:text})})
    .then(function(r){return r.json();})
    .then(function(j){
      if(j.ok){ st.className='ok'; st.textContent='تم نطق النص بواسطة النظام'; }
      else { st.className='err'; st.textContent='فشل: '+(j.error||j.stderr||('code '+j.code)); }
      btn.disabled=false;
    })
    .catch(function(e){ st.className='err'; st.textContent='فشل الاتصال: '+e.message; btn.disabled=false; });
};
</script>
</body>
</html>"""


def read_meminfo():
    info = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    info[parts[0]] = int(parts[1].strip().split()[0])
    except OSError:
        pass
    total_gb = round(info.get("MemTotal", 0) / 1048576, 2)
    avail_gb = round(info.get("MemAvailable", 0) / 1048576, 2)
    swap_total = round(info.get("SwapTotal", 0) / 1048576, 2)
    swap_free = round(info.get("SwapFree", 0) / 1048576, 2)
    return {
        "ram_total_gb": total_gb,
        "ram_used_gb": round(max(0.0, total_gb - avail_gb), 2),
        "ram_avail_gb": avail_gb,
        "zram_used_gb": round(max(0.0, swap_total - swap_free), 2),
        "zram_total_gb": swap_total,
    }


def read_storage():
    for path in (config.HOME_DIR, "/data/data/com.termux/files"):
        try:
            usage = shutil.disk_usage(path)
            return {
                "storage_total_gb": round(usage.total / (1024**3), 1),
                "storage_free_gb": round(usage.free / (1024**3), 1),
            }
        except OSError:
            continue
    return {"storage_total_gb": 0, "storage_free_gb": 0}


class ProAIHandler(http.server.BaseHTTPRequestHandler):
    PUBLIC_ASSETS = {"/manifest.json": "application/manifest+json", "/icon.svg": "image/svg+xml"}

    def _local_origin(self, *, write=False, public=False):
        # Only the intended loopback listener, not arbitrary Host or web origins.
        port = self.server.server_address[1]
        hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in hosts:
            return False
        if public:
            return True
        if origin is not None and origin != "http://%s" % host:
            return False
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return False
        return not write or origin == "http://%s" % host

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        super().end_headers()

    def log_message(self, format, *args):
        pass

    def _local_api_ok(self):
        """The glue's door: loopback only, for the page or for a local program calling in.

        A browser request carries Origin and must match the page exactly; a server-to-server
        call from n8n or OpenClaw carries no Origin, which is allowed because the listener is
        loopback-only and the Host header still has to be this machine and port.
        """
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in {"127.0.0.1:%d" % port, "localhost:%d" % port}:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != "http://%s" % host:
            return False
        return True

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        public = path in self.PUBLIC_ASSETS or path in ("/", "/index.html", "/tts", "/tts.html")
        if not self._local_origin(public=public):
            return self._send_json({"error": "Forbidden origin"}, 403)

        if re.fullmatch(r"/(?:studio-greeting|studio-app)-[0-9a-f]{64}\.apk", path):
            # This is an explicit, same-origin download of the one generated artifact.
            if self.headers.get("Sec-Fetch-Site") != "same-origin":
                return self._send_json({"error": "Open this download from Studio"}, 403)
            try:
                with open(os.path.join(DATA_DIR, path[1:]), "rb") as apk:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.android.package-archive")
                    self.send_header("Content-Disposition", 'attachment; filename="Studio-App.apk"')
                    self.send_header("Content-Length", str(os.fstat(apk.fileno()).st_size))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    shutil.copyfileobj(apk, self.wfile)
            except FileNotFoundError:
                return self._send_json({"error": "No APK built yet"}, 404)
            return
        if path == "/api/health":
            return self._send_json(system.health())
        if path == "/api/system":
            return self._send_json({"system": system.masked_system(),
                                    "status": system.health()["parts"],
                                    "version": __version__})
        if path == "/api/telemetry":
            cfg = config.load_config()
            online = engine.ENGINE.health()
            return self._send_json({
                "ai_online": online,
                "active_model": engine.ENGINE.running_model() if online else None,
                "provider": cfg.get("provider", "local"),
                "cloud_provider": cfg.get("cloud_provider", "gemini"),
                "battery": actions.battery(),
                **read_meminfo(),
                **read_storage(),
            })
        if path == "/tts" or path == "/tts.html":
            body = TTS_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/models":
            return self._send_json({"models": engine.discover_models()})
        if path == "/api/config":
            return self._send_json(config.masked_config(config.load_config()))
        if path == "/api/chats":
            return self._send_json({"chats": config.load_chats()})
        if path == "/api/logs":
            log_path = os.path.join(config.HOME_DIR, "proai-llama.log")
            lines = []
            if os.path.isfile(log_path):
                try:
                    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()[-40:]
                except Exception:
                    pass
            return self._send_json({"log": "".join(lines)})
        if path == "/" or path == "/index.html":
            idx_path = os.path.join(BASE_DIR, "index.html")
            with open(idx_path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(body)
            return
        if path in self.PUBLIC_ASSETS:
            try:
                with open(os.path.join(BASE_DIR, path[1:]), "rb") as f:
                    body = f.read()
            except OSError:
                return self._send_json({"error": "Not found"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", self.PUBLIC_ASSETS[path])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._send_json({"error": "Not found"}, 404)

    def _open_selected_apk(self):
        if self.headers.get_content_type() != "application/vnd.android.package-archive":
            return self._send_json({"error": "Expected APK content"}, 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json({"error": "Invalid content length"}, 400)
        if not 0 < length <= 32 * 1024 * 1024:
            return self._send_json({"error": "Invalid APK size"}, 413)
        try:
            if not APK_HANDOFF_LOCK.acquire(blocking=False):
                return self._send_json({"error": "APK handoff already in progress"}, 409)
            try:
                self.connection.settimeout(15)
                with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix="apk-check-") as folder:
                    draft = os.path.join(folder, "selected.apk")
                    with open(draft, "xb") as out:
                        remaining = length
                        while remaining:
                            chunk = self.rfile.read(min(remaining, 65536))
                            if not chunk:
                                return self._send_json({"error": "Incomplete upload"}, 400)
                            out.write(chunk)
                            remaining -= len(chunk)
                    prefix = actions.BIN_DIR + "/"
                    verified = subprocess.run([prefix + "apksigner", "verify", draft], stdin=subprocess.DEVNULL,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                    if verified.returncode != 0:
                        return self._send_json({"error": "APK signature could not be verified"}, 422)
                    # A single verified handoff copy is retained so Android can read the URI after the intent returns.
                    digest = hashlib.sha256()
                    with open(draft, "rb") as verified_file:
                        for part in iter(lambda: verified_file.read(65536), b""):
                            digest.update(part)
                    handoff = os.path.join(DATA_DIR, "studio-selected-%s.apk" % digest.hexdigest())
                    if not os.path.exists(handoff) and sum(1 for entry in os.scandir(DATA_DIR) if re.fullmatch(r"studio-selected-[0-9a-f]{64}\.apk", entry.name)) >= 6:
                        return self._send_json({"error": "APK handoff storage full"}, 507)
                    os.chmod(draft, 0o600)
                    os.replace(draft, handoff)
                    opener = subprocess.run([prefix + "termux-open", "--content-type", "application/vnd.android.package-archive", handoff],
                                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
                    if opener.returncode:
                        return self._send_json({"error": "Android installer could not be opened"}, 503)
            finally:
                APK_HANDOFF_LOCK.release()
            return self._send_json({"ok": True})
        except (OSError, subprocess.TimeoutExpired):
            return self._send_json({"error": "APK handoff unavailable"}, 503)

    def _run_action(self):
        """POST /api/action: run one named action for n8n or OpenClaw and return its result."""
        sysmap = system.load_system()
        token = sysmap.get("api_token") or ""
        if token:
            sent = self.headers.get("X-ProAI-Token", "")
            if not hmac.compare_digest(sent.encode("utf-8"), token.encode("utf-8")):
                return self._send_json({"ok": False, "error": "Bad or missing X-ProAI-Token"}, 401)
        if self.headers.get_content_type() != "application/json":
            return self._send_json({"ok": False, "error": "Expected application/json"}, 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json({"ok": False, "error": "Invalid content length"}, 400)
        if not 0 < length <= 1024 * 1024:
            return self._send_json({"ok": False, "error": "Invalid body size"}, 413)
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeError, ValueError, RecursionError):
            return self._send_json({"ok": False, "error": "Invalid JSON"}, 400)
        if not isinstance(payload, dict):
            return self._send_json({"ok": False, "error": "Expected a JSON object"}, 400)
        name = payload.get("action")
        if not isinstance(name, str) or not name.strip():
            return self._send_json({"ok": False, "error": "Expected 'action' as text",
                                    "actions": system.list_actions()}, 400)
        args = payload.get("args") or {}
        try:
            result = system.run_action(name.strip(), args)
        except system.ActionError as e:
            logs.log("api", "action %s refused: %s" % (name, e.message))
            return self._send_json({"ok": False, "error": e.message}, e.status)
        except Exception as e:
            logs.log("api", "action %s failed: %s: %s" % (name, type(e).__name__, e))
            return self._send_json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 500)
        logs.log("api", "action %s ok" % name)
        return self._send_json({"ok": True, "action": name, "result": result})

    def do_POST(self):
        if self.path == "/api/action":
            if not self._local_api_ok():
                return self._send_json({"error": "Forbidden origin"}, 403)
            return self._run_action()
        if not self._local_origin(write=True):
            return self._send_json({"error": "Forbidden origin"}, 403)
        if self.path == "/api/install-apk":
            return self._open_selected_apk()
        if self.headers.get_content_type() != "application/json":
            return self._send_json({"error": "Expected application/json"}, 415)
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send_json({"error": "Invalid content length"}, 400)
        if not 0 < length <= 32 * 1024 * 1024:
            return self._send_json({"error": "Invalid body size"}, 413)
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeError, ValueError, RecursionError):
            return self._send_json({"error": "Invalid JSON"}, 400)
        if not isinstance(payload, dict):
            return self._send_json({"error": "Expected a JSON object"}, 400)

        if path == "/api/build-greeting":
            greeting = payload.get("greeting")
            if set(payload) != {"greeting"} or not isinstance(greeting, str) or not 1 <= len(greeting.strip()) <= 100 or any(not c.isprintable() for c in greeting):
                return self._send_json({"error": "Expected one line of greeting text, up to 100 characters"}, 400)
            if not APK_BUILD_LOCK.acquire(blocking=False):
                return self._send_json({"error": "Build already in progress"}, 409)
            try:
                from apk_template import build
                with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix="greeting-build-") as folder:
                    result = build(folder, greeting.strip())
                    digest = hashlib.sha256(result.read_bytes()).hexdigest()
                    name = "studio-greeting-%s.apk" % digest
                    existing = sorted((entry for entry in os.scandir(DATA_DIR) if re.fullmatch(r"studio-greeting-[0-9a-f]{64}\.apk", entry.name)), key=lambda entry: entry.stat().st_mtime)
                    for entry in existing[:-5] if len(existing) >= 6 else ():
                        os.unlink(entry.path)
                    os.chmod(result, 0o600)
                    os.replace(result, os.path.join(DATA_DIR, name))
                return self._send_json({"ok": True, "download": "/" + name})
            except (ImportError, OSError, subprocess.SubprocessError):
                return self._send_json({"error": "Local APK build failed"}, 503)
            finally:
                APK_BUILD_LOCK.release()

        if path == "/api/tts":
            raw_text = payload.get("text")
            text = raw_text.strip() if isinstance(raw_text, str) else ""
            if text.startswith("-") or "\x00" in text:
                return self._send_json({"error": "Invalid TTS text"}, 400)
            if not text:
                return self._send_json({"ok": False, "error": "empty text"}, 400)
            if len(text) > 2000:
                text = text[:2000]
            result = actions.speak(text)
            if result.get("ok"):
                return self._send_json(result)
            if result.get("error") == "timeout speaking":
                return self._send_json(result, 504)
            if result.get("error") == "termux-tts-speak not installed":
                return self._send_json(result, 500)
            return self._send_json(result)
        if path == "/api/notify":
            title = payload.get("title")
            body = payload.get("body")
            if set(payload) - {"title", "body"} or not isinstance(title, str) or not isinstance(body, str):
                return self._send_json({"ok": False, "error": "Expected title and body text"}, 400)
            title = title.strip()[:80]
            body = body.strip()[:400]
            bad = any(ord(c) < 32 and c != "\n" for c in title + body)
            if not title or not body or bad:
                return self._send_json({"ok": False, "error": "Empty or invalid notification text"}, 400)
            result = actions.notify(title, body)
            if result.get("ok"):
                return self._send_json(result)
            if result.get("error") == "termux-notification not installed":
                return self._send_json(result, 500)
            return self._send_json(result, 503)
        if path == "/api/torch":
            action = payload.get("action")
            if set(payload) != {"action"} or action not in ("on", "off"):
                return self._send_json({"ok": False, "error": "Invalid torch action"}, 400)
            ok, err = actions.torch(action)
            if ok:
                return self._send_json({"ok": True, "action": action})
            return self._send_json({"ok": False, "error": err}, 504 if "timed out" in err else 503)
        if path == "/api/vibrate":
            if set(payload) != {"action"} or payload.get("action") != "vibrate":
                return self._send_json({"ok": False, "error": "Invalid vibrate action"}, 400)
            ok, err = actions.vibrate()
            if ok:
                return self._send_json({"ok": True, "action": "vibrate"})
            if err == "Vibration requested too recently":
                return self._send_json({"ok": False, "error": err}, 429)
            return self._send_json({"ok": False, "error": err}, 504 if "timed out" in err else 503)
        if path == "/api/device-action":
            kind = payload.get("kind")
            if kind != "whatsapp" or not isinstance(payload.get("text"), str): return self._send_json({"error":"invalid_action"},400)
            routed=device_tools.intent(payload["text"])
            if not routed or routed[0] != "whatsapp_prefill": return self._send_json({"reply":"مش قادر أحدد نص الرسالة أو الهدف."})
            reply=device_tools.execute(*routed)
            return self._send_json({"reply":reply})
        if path == "/api/exec/approve":
            from . import execution
            request_id = payload.get("id")
            if not isinstance(request_id, str) or set(payload) != {"id"}:
                return self._send_json({"ok": False, "error": "Invalid approval id"}, 400)
            result = execution.approve(request_id)
            if not result.get("ok"): return self._send_json(result, 404)
            return self._send_json(result)
        if path == "/api/exec":
            cmd = payload.get("cmd")
            if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd or len(cmd) > 4000:
                return self._send_json({"error": "Expected one shell command"}, 400)
            from . import execution
            result = execution.request(cmd)
            try: data = json.loads(result)
            except Exception: data = {"message": result}
            logs.log("web", "exec requested cmd=%s mode=%s" % (actions.redact(cmd)[:200], config.load_config().get("execution_mode", "review")))
            if data.get("approval_required"): return self._send_json(data, 202)
            return self._send_json({"stdout": data.get("output", ""), "stderr": "", "code": data.get("code", 0)})
        if path == "/api/config":
            updates = {}
            for k, v in payload.items():
                if k in ("gemini_key", "openai_key", "openrouter_key"):
                    if isinstance(v, str) and v.strip() and v != "***" and "..." not in v:
                        updates[k] = v.strip()
                elif k in ("gemini_model", "openai_model", "openrouter_model", "custom_system_prompt") and isinstance(v, str):
                    updates[k] = v
                elif k == "execution_mode" and v in ("review", "turbo", "safe"):
                    updates[k] = v
                elif k == "system" and isinstance(v, dict):
                    try:
                        updates["system"] = system.clean_system_update(v)
                    except ValueError as e:
                        return self._send_json({"error": str(e)}, 400)
            cfg = config.save_config(updates)
            return self._send_json(config.masked_config(cfg))

        if path == "/api/chats":
            chats = config.load_chats()
            chat_id = payload.get("id") or str(uuid.uuid4())[:8]
            entry = {
                "id": chat_id,
                "title": (payload.get("title") or "New Chat")[:60],
                "updated_at": int(time.time()),
                "messages": payload.get("messages", []),
            }
            chats = [c for c in chats if c.get("id") != chat_id]
            chats.insert(0, entry)
            config.save_chats(chats[:50])
            return self._send_json({"chat": entry})

        if path == "/api/chats/delete":
            chat_id = payload.get("id")
            chats = [c for c in config.load_chats() if c.get("id") != chat_id]
            config.save_chats(chats)
            return self._send_json({"ok": True})

        if path == "/api/stop-ai":
            engine.ENGINE.stop("page")
            return self._send_json({"status": "stopped"})

        if path == "/api/start-ai":
            model_path = payload.get("path", "")
            available = {m["path"] for m in engine.discover_models()}
            if not isinstance(model_path, str) or model_path not in available:
                return self._send_json({"error": "Model not found in allowed paths"}, 404)
            cfg = config.load_config()
            ok, reason = engine.ENGINE.start(
                model_path,
                ctx=payload.get("ctx_size") or cfg.get("ctx_size"),
                threads=payload.get("threads") or cfg.get("threads"),
                ngl=payload.get("gpu_layers") if "gpu_layers" in payload else cfg.get("gpu_layers", 0),
                wait_seconds=0,
            )
            if reason == "missing_binary":
                return self._send_json({"error": "llama-server binary missing"}, 404)
            if reason == "already":
                return self._send_json({"status": "already_running", "model": os.path.basename(model_path)})
            return self._send_json({"status": "starting", "model": os.path.basename(model_path)})

        if path == "/api/chat":
            cfg = config.load_config()
            messages = list(payload.get("messages", []))
            device_aware = payload.get("device_aware", False)
            search_mode = payload.get("search_mode", "off")
            if payload.get("web_search") is True and search_mode == "off":
                search_mode = "on"

            provider = payload.get("provider") or cfg.get("provider", "local")
            if provider not in ("local", "gemini", "openai", "openrouter", "groq", "team"):
                return self._send_json({"error": "Provider disabled or unsupported"}, 400)
            temperature = float(payload.get("temperature", 0.6))
            max_tokens = max(int(payload.get("max_tokens") or 2048), providers.MAX_OUT_TOKENS)

            if not messages or messages[0].get("role") != "system":
                messages.insert(0, {"role": "system", "content": "You are a helpful AI assistant. Answer in clean, natural Arabic prose when the user writes Arabic. Never use ASCII separator lines, tables, or decorative dash rules. Answer in clean, natural Arabic prose when the user writes Arabic. Do not use ASCII separator lines, horizontal rules, tables, or decorative dashes."})

            if cfg.get("custom_system_prompt"):
                messages[0]["content"] += "\n\n[User Custom Instructions]: %s" % cfg["custom_system_prompt"]

            if provider == "local" and "/no_think" not in messages[0]["content"] and not payload.get("enable_thinking", False):
                messages[0]["content"] += " /no_think"

            if device_aware:
                tel = dict(read_meminfo(), **read_storage(), battery=actions.battery())
                messages[0]["content"] += (
                    "\n[Live Device Telemetry: POCO X8 Pro | RAM %s/%s GB | Free Storage %s/%s GB | Battery %s%%]"
                    % (tel["ram_used_gb"], tel["ram_total_gb"], tel["storage_free_gb"],
                       tel["storage_total_gb"], tel["battery"]["level"])
                )

            last_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
            # Route explicit device commands before any model call, regardless of selected provider.
            routed = device_tools.intent(last_user) if last_user else None
            if routed is not None:
                try:
                    reply = device_tools.execute(*routed)
                except Exception as exc:
                    reply = "تعذر تنفيذ أمر الهاتف: " + type(exc).__name__
                    logs.log("web", "device route failed: %s" % type(exc).__name__)
                if isinstance(reply, str) and reply.lstrip().startswith("{"):
                    try:
                        approval = json.loads(reply)
                    except ValueError:
                        approval = None
                    if isinstance(approval, dict) and approval.get("approval_required"):
                        return self._send_json(approval, 202)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
                logs.log("web", "device route executed: %s" % routed[0])
                return
            # Fixed, explicitly validated local phone tools. Clipboard is write-only here.
            if provider in ("groq", "local", "gemini") and last_user:
                try:
                    reply = core.route(messages, provider, payload, cfg)
                except Exception as exc:
                    reply = None
                    logs.log("web", "device tool selection failed: %s" % type(exc).__name__)
                if isinstance(reply, str) and reply.lstrip().startswith("{"):
                    try:
                        approval = json.loads(reply)
                    except ValueError:
                        approval = None
                    if isinstance(approval, dict) and approval.get("approval_required"):
                        return self._send_json(approval, 202)
                if reply is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    logs.log("web", "allowlisted phone tool executed")
                    return
            do_search = (search_mode == "on") or (search_mode == "auto" and providers.should_auto_search(last_user, providers.STUDIO_SEARCH_TRIGGERS))
            search_hits = []
            search_note = ""

            if do_search and last_user:
                hits, err = providers.web_search(last_user)
                if hits:
                    search_hits = hits
                    ctx = "\n".join("[%d] %s: %s (%s)" % (i + 1, h["title"], h["snippet"], h["url"]) for i, h in enumerate(hits))
                    messages[0]["content"] += "\n\n[Live Web Search Results for '%s':\n%s\nCite sources as [1], [2], etc. when helpful.]" % (last_user, ctx)
                    search_note = "Web Search: %d sources" % len(hits)
                elif err:
                    search_note = "Web Search failed (%s)" % err

            try:
                if provider == "local":
                    engine.ENGINE.begin_request()
                    try:
                        # If llama-server is currently booting or loading model, wait up to 30s
                        if not engine.ENGINE.health():
                            try:
                                is_booting = subprocess.run(["pgrep", "-f", "llama-server"], capture_output=True).returncode == 0
                            except OSError:
                                is_booting = False
                            if not is_booting:
                                return self._send_json({"error": "المحرك متوقف حاليًا — اضغط على (اختر الموديل) بالأعلى وشغّل أي موديل."}, 503)
                            for _ in range(30):
                                time.sleep(1.0)
                                if engine.ENGINE.health():
                                    break
                            if not engine.ENGINE.health():
                                return self._send_json({"error": "الموديل لسه بيحمل في الذاكرة، استنى ثواني وجرب تاني."}, 503)
                        providers.stream_openai_compatible(
                            self,
                            "%s/v1/chat/completions" % engine.LLAMA_URL,
                            "", "", messages, temperature, max_tokens,
                            search_hits=search_hits,
                            search_note=search_note,
                        )
                    finally:
                        engine.ENGINE.end_request()
                elif provider == "gemini":
                    key = cfg.get("gemini_key", "")
                    if not key:
                        return self._send_json({"error": "Gemini API key not configured in Settings"}, 400)
                    providers.stream_gemini(
                        self, key,
                        payload.get("cloud_model") or cfg.get("gemini_model", "gemini-3.5-flash-lite"),
                        messages, temperature, max_tokens,
                        search_hits=search_hits, search_note=search_note,
                    )
                elif provider == "openai":
                    key = cfg.get("openai_key", "")
                    if not key:
                        return self._send_json({"error": "OpenAI API key not configured in Settings"}, 400)
                    providers.stream_openai_compatible(
                        self, "https://api.openai.com/v1/chat/completions", key,
                        payload.get("cloud_model") or cfg.get("openai_model", "gpt-4o-mini"),
                        messages, temperature, max_tokens,
                        search_hits=search_hits, search_note=search_note,
                    )
                elif provider == "groq":
                    key = cfg.get("groq_key", "")
                    if not key:
                        return self._send_json({"error": "Groq API key not configured in Settings"}, 400)
                    providers.stream_groq_robust(
                        self, key,
                        payload.get("cloud_model") or cfg.get("groq_model", "openai/gpt-oss-20b"),
                        messages, temperature, max(max_tokens, 1024),
                        search_hits=search_hits, search_note=search_note,
                    )
                elif provider == "openrouter":
                    key = cfg.get("openrouter_key", "")
                    if not key:
                        return self._send_json({"error": "OpenRouter API key not configured in Settings"}, 400)
                    providers.stream_openai_compatible(
                        self, "https://openrouter.ai/api/v1/chat/completions", key,
                        payload.get("cloud_model") or cfg.get("openrouter_model", "deepseek/deepseek-chat-v3-0324:free"),
                        messages, temperature, max_tokens,
                        extra_headers={"HTTP-Referer": "http://localhost:8090", "X-Title": "ProAI Studio"},
                        search_hits=search_hits, search_note=search_note,
                    )
                elif provider == "team":
                    members = []
                    if cfg.get("gemini_key"):
                        members.append(("gemini", "Gemini"))
                    if cfg.get("openai_key"):
                        members.append(("openai", "ChatGPT"))
                    if cfg.get("openrouter_key"):
                        members.append(("openrouter", "OpenRouter"))
                    if engine.ENGINE.health():
                        members.append(("local", "Local GGUF"))
                    if len(members) < 2:
                        return self._send_json({"error": "وضع الفريق محتاج موديلين على الأقل (مثلاً مفتاح Gemini + مفتاح ChatGPT أو موديل محلي شغال)."}, 400)

                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    if search_note or search_hits:
                        self.wfile.write(("data: " + json.dumps({"proai_meta": search_note, "sources": search_hits or []}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        self.wfile.flush()

                    prior_replies = []
                    for idx, (prov_id, label) in enumerate(members):
                        header_txt = "\n\n### 🤖 %s\n" % label if idx > 0 else "### 🤖 %s\n" % label
                        self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": header_txt}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        self.wfile.flush()
                        step_msgs = [dict(m) for m in messages]
                        if prov_id == "local" and "/no_think" not in step_msgs[0]["content"]:
                            step_msgs[0]["content"] += " /no_think"
                        if prior_replies:
                            peer_ctx = "\n\n".join("[%s replied]:\n%s" % (p_lbl, p_txt) for p_lbl, p_txt in prior_replies)
                            step_msgs[-1]["content"] = (
                                "%s\n\n[Other AI model(s) already replied below. Review their answer, correct any mistake, add missing points, and collaborate concisely:]\n%s"
                                % (step_msgs[-1]["content"], peer_ctx)
                            )
                        try:
                            ans = providers.call_provider_sync(prov_id, cfg, step_msgs, temperature, providers.MAX_OUT_TOKENS)
                        except Exception as ex:
                            ans = "(تعذر رد %s: %s)" % (label, ex)
                        if not (ans or "").strip():
                            ans = providers.EMPTY_NOTICE
                        prior_replies.append((label, ans))
                        self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": ans}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    return self._send_json({"error": "Unknown provider: %s" % provider}, 400)
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")[:300]
                return self._send_json({"error": "Provider HTTP %s: %s" % (e.code, err_body)}, 502)
            except urllib.error.URLError as e:
                return self._send_json({"error": "Engine offline or unreachable: %s" % e}, 503)
            return

        return self._send_json({"error": "Not found"}, 404)


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve():
    server = ThreadedServer((HOST, PORT), ProAIHandler)
    logs.log("web", "Studio page on http://%s:%d" % (HOST, PORT))
    server.serve_forever()
