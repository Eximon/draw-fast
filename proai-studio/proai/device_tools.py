import json
import re
import shutil
import tempfile
import hashlib
import os
import subprocess
import urllib.request
import urllib.parse
import shlex
import urllib.parse

from . import actions, providers, config
from . import execution


def _tool(name, desc, props):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props,
                          "required": list(props), "additionalProperties": False}, "strict": True}}


TOOLS = [
    _tool("flashlight_on", "Turn the phone flashlight on.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("flashlight_off", "Turn the phone flashlight off.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("vibrate", "Vibrate the phone once.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("notify", "Show one notification to the user.", {"text": {"type": "string", "minLength": 1, "maxLength": 250}}),
    _tool("screenshot", "Capture a screenshot and save it on the phone.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("open_app", "Open an installed app by name. Supported app: WhatsApp.", {"name": {"type": "string", "enum": ["WhatsApp"]}}),
    _tool("whatsapp_prefill", "Open WhatsApp with a user-provided message pre-filled. Never choose an unverified third-party recipient; use self-chat only when the user explicitly says to themselves.", {"text": {"type": "string", "minLength": 1, "maxLength": 1000}, "self": {"type": "boolean"}}),
    _tool("read_screen", "Read visible screen via the locally paired accessibility bridge.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("tap_text", "Tap a visible text label using accessibility.", {"text": {"type": "string", "minLength": 1, "maxLength": 120}}),
    _tool("type_text", "Type into the focused text field using accessibility.", {"text": {"type": "string", "minLength": 1, "maxLength": 500}}),
    _tool("scroll", "Scroll the current screen in one direction.", {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]}}),
    _tool("back", "Navigate back using accessibility.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("home", "Go to the home screen using accessibility.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("battery_status", "Read battery level.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("volume_up", "Raise media volume one step.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("volume_down", "Lower media volume one step.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("clipboard_write", "Copy text to the phone clipboard locally. Never read or return clipboard contents.", {"text": {"type": "string", "maxLength": 2000}}),
    _tool("speak", "Speak a short text aloud on the phone.", {"text": {"type": "string", "minLength": 1, "maxLength": 500}}),
    _tool("set_timer", "Open the Android timer UI. User confirms the timer there.", {"seconds": {"type": "integer", "minimum": 1, "maximum": 86400}}),
    _tool("list_notifications", "List notifications via Termux notification access when available.", {"confirm": {"type": "boolean", "const": True}}),
    _tool("close_app", "Force-stop only supported user app WhatsApp.", {"name": {"type": "string", "enum": ["WhatsApp"]}}),
    _tool("build_app", "Build and sign a simple Android greeting app, then keep it ready for install_app.", {"name": {"type": "string", "minLength": 1, "maxLength": 50}, "package_id": {"type": "string", "minLength": 7, "maxLength": 180}, "text": {"type": "string", "minLength": 1, "maxLength": 100}}),
    _tool("install_app", "Open Android installer for the latest locally built app with the matching package id. User must confirm installation.", {"package_id": {"type": "string", "minLength": 7, "maxLength": 180}}),
    _tool("browser_task", "Use Chrome on the phone ONLY when the user explicitly asks to open Chrome or a site and interact with it (click, fill, read a specific page). Never for news, search or research: use web_search. Never pays, buys, sends or logs in.", {"goal": {"type": "string", "minLength": 3, "maxLength": 300}}),
    _tool("play_media", "Actually PLAY a song, video or playlist: opens YouTube results and starts the first matching video on the phone. Use for any request to play, listen to, or put on music or a video.", {"query": {"type": "string", "minLength": 2, "maxLength": 120}}),
    _tool("web_search", "Fast background web search for news, prices, facts, research and any search question. No browser. Use this by default.", {"query": {"type": "string", "minLength": 2, "maxLength": 240}}),
    _tool("set_execution_mode", "Change Studio execution mode. Review, turbo, or safe.", {"mode": {"type": "string", "enum": ["review", "turbo", "safe"]}}),
    _tool("search_media", "Open YouTube search results for a song, artist, playlist or video so the user can pick and play it. Use for any request to play music or a video.", {"query": {"type": "string", "minLength": 2, "maxLength": 120}}),
    _tool("media_control", "Control media already playing on the phone: play_pause, stop, next or previous track.", {"action": {"type": "string", "enum": ["play_pause", "stop", "next", "previous"]}}),
    _tool("shell", "Run one fixed command through Studio's mode-gated shell executor. Never compose destructive or messaging commands in safe mode.", {"command": {"type": "string", "minLength": 1, "maxLength": 300}}),
]


def _rish(command, timeout=10):
    try:
        p = subprocess.run(["rish", "-c", command], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:
        return False, type(exc).__name__


def _open_on_phone(url):
    """Open a URL on the phone through the Shizuku shell, which may start activities from the background."""
    try:
        out = subprocess.run(["rish", "-c", "am start -a android.intent.action.VIEW -d '%s'" % url.replace("'", "")],
                             timeout=15, capture_output=True, text=True)
    except Exception as exc:
        return False, type(exc).__name__
    text = (out.stdout or "") + (out.stderr or "")
    if out.returncode != 0 or "Error" in text or "Exception" in text:
        return False, (text.strip()[-160:] or "am failed")
    return True, ""


def execute(name, args):
    if not isinstance(args, dict):
        return None
    if name in ("flashlight_on", "flashlight_off") and args == {"confirm": True}:
        ok, err = actions.torch("on" if name == "flashlight_on" else "off")
        return ("شغّلت الفلاش." if name == "flashlight_on" else "طفيت الفلاش.") if ok else "ما قدرتش أتحكم بالفلاش: " + str(err)
    if name == "browser_task" and set(args) == {"goal"} and not _wants_browser(_LAST_USER[0]):
        return execute("web_search", {"query": args["goal"].strip()[:240]})
    if name == "browser_task" and set(args) == {"goal"} and isinstance(args["goal"], str) and args["goal"].strip():
        from . import browser_agent
        cfg = config.load_config()
        if _BROWSER_LLM:
            base, key, model = _BROWSER_LLM
        elif cfg.get("gemini_key"):
            base, key, model = "https://generativelanguage.googleapis.com/v1beta/openai", cfg["gemini_key"], cfg.get("gemini_model", "gemini-2.5-flash")
        else:
            base, key, model = "https://api.groq.com/openai/v1", cfg.get("groq_key", ""), cfg.get("groq_model", "openai/gpt-oss-20b")
        try:
            return browser_agent.run(args["goal"].strip()[:300], base, key, model)
        except Exception as exc:
            return "وكيل المتصفح وقف: " + type(exc).__name__ + " " + str(exc)[:120]
    if name == "search_media" and set(args) == {"query"} and isinstance(args["query"], str) and args["query"].strip():
        import urllib.parse
        url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(args["query"].strip())
        ok, err = _open_on_phone(url)
        if not ok:
            return "ما قدرتش أفتح يوتيوب: " + err
        return "فتحتلك نتايج يوتيوب لـ " + args["query"].strip() + "، اختار اللي يعجبك."
    if name == "play_media" and set(args) == {"query"} and isinstance(args["query"], str) and args["query"].strip():
        import urllib.parse, time as _time
        from . import browser_agent as _ba
        query = args["query"].strip()[:120]
        _ba._rish("am start -a android.intent.action.VIEW -d 'https://m.youtube.com/results?search_query=%s'" % urllib.parse.quote_plus(query))
        focused = False
        for _ in range(12):
            _time.sleep(1.5)
            focus = _ba._rish("dumpsys window | grep -m1 mCurrentFocus").stdout.lower()
            if "youtube" in focus or "com.android.chrome" in focus:
                focused = True
                break
        if not focused:
            return "فتحتلك نتايج يوتيوب لـ %s. افتح الفيديو اللي يعجبك بإيدك، ساعتها أقدر أتحكم فيه." % query
        items = _ba.read_screen()
        # first real video title: a clickable element with a long label (not a button or tab)
        words = [w for w in query.lower().split() if len(w) > 2]
        target = next((i for i in items if i["click"] and len(i["label"]) >= 15 and not any(w in i["label"].lower() for w in ("search", "بحث", "menu", "القائمة", "sign", "دخول")) and (not words or any(w in i["label"].lower() for w in words))), None)
        if not target:
            return "فتحتلك نتايج يوتيوب لـ %s، لكن ما لقيتش فيديو أقدر أضغط عليه." % query
        _ba._rish("input tap %d %d" % (target["x"], target["y"]))
        return "شغّلت %s على يوتيوب. تقدر تقولي وقّفها أو غيّرها أو الأغنية اللي بعدها." % target["label"][:60]
    if name == "media_control" and set(args) == {"action"}:
        keys = {"play_pause": 85, "stop": 86, "next": 87, "previous": 88}
        code = keys.get(args["action"])
        if code is None:
            return "الأمر ده مش مدعوم."
        try:
            subprocess.run(["rish", "-c", "input keyevent %d" % code], timeout=10, check=True, capture_output=True)
        except Exception as exc:
            return "ما قدرتش أتحكم في التشغيل: " + type(exc).__name__
        return {"play_pause": "تم تشغيل/إيقاف الميديا.", "stop": "وقفت التشغيل.", "next": "الأغنية اللي بعدها.", "previous": "الأغنية اللي قبلها."}[args["action"]]
    if name == "vibrate" and args == {"confirm": True}:
        ok, err = actions.vibrate()
        if ok: return "اهتز الموبايل."
        return "ما قدرتش أشغّل الهزة: " + ("استنى 10 ثواني بين الهزات." if err == "Vibration requested too recently" else str(err))
    if name == "notify" and set(args) == {"text"} and isinstance(args["text"], str) and args["text"].strip():
        result = actions.notify("Studio", args["text"].strip()[:250])
        return "بعتلك الإشعار." if result.get("ok") else "ما قدرتش أبعت الإشعار: " + str(result.get("error") or result.get("stderr") or "خطأ")
    if name == "screenshot" and args == {"confirm": True}:
        ok, out = _rish("mkdir -p /storage/emulated/0/Pictures/Studio && screencap -p /storage/emulated/0/Pictures/Studio/screenshot-studio.png", 15)
        return "حفظت لقطة الشاشة في Pictures/Studio على الجهاز." if ok else "ما قدرتش أصور الشاشة: " + out[:160]
    if name == "open_app" and args == {"name": "WhatsApp"}:
        ok, out = _rish("cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p com.whatsapp", 8)
        activity = out.strip().splitlines()[-1] if ok and out.strip() else ""
        if not activity or "/" not in activity: return "مش لاقي واتساب على الجهاز."
        if not re.fullmatch(r"[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+", activity): return "اسم نشاط واتساب غير صالح."
        ok, out = _rish("am start -n " + activity, 8)
        return "فتحت واتساب." if ok else "ما قدرتش أفتح واتساب: " + out[:160]
    if name == "close_app" and args == {"name": "WhatsApp"}:
        ok,out=_rish("am force-stop com.whatsapp",8)
        return "قفلت واتساب." if ok else "ما قدرتش أقفل واتساب."
    if name == "set_timer" and set(args)=={"seconds"} and isinstance(args["seconds"],int):
        sec=max(1,min(86400,args["seconds"]))
        ok,out=_rish("am start -a android.intent.action.SET_TIMER --ei android.intent.extra.alarm.LENGTH %d --ez android.intent.extra.alarm.SKIP_UI false"%sec,10)
        return "فتحت شاشة المؤقت لمدة %d ثانية؛ أكّدها من تطبيق الساعة."%sec if ok else "ما قدرتش أفتح المؤقت."
    if name == "list_notifications" and args=={"confirm":True}:
        try:
            p=subprocess.run(["termux-notification-list"],capture_output=True,text=True,timeout=8)
            return "الإشعارات: "+p.stdout[:1000] if p.returncode==0 else "إذن قراءة الإشعارات غير متاح."
        except Exception:return "إذن قراءة الإشعارات غير متاح."
    if name == "battery_status" and args == {"confirm": True}:
        battery = actions.battery()
        level = battery.get("level")
        return ("مستوى البطارية %s%%." % level) if isinstance(level, (int, float)) else "ما قدرتش أقرأ مستوى البطارية."
    if name in ("volume_up", "volume_down") and args == {"confirm": True}:
        try:
            q = subprocess.run(["termux-volume"], capture_output=True, text=True, timeout=5)
            if q.returncode: return "ما قدرتش أقرأ مستوى الصوت."
            data = json.loads(q.stdout)
            row = next(x for x in data if x.get("stream") == "music")
            current, maximum = int(row.get("volume", row.get("current_volume", 0))), max(1, int(row.get("max", row.get("max_volume", 15))))
            value = max(0, min(maximum, current + max(1, maximum // 10) * (1 if name == "volume_up" else -1)))
            p = subprocess.run(["termux-volume", "music", str(value)], capture_output=True, text=True, timeout=5)
            if p.returncode: return "ما قدرتش أغير مستوى الصوت."
            return "عليت صوت الوسائط." if name == "volume_up" else "وطيّت صوت الوسائط."
        except Exception: return "ما قدرتش أغير مستوى الصوت."
    if name == "build_app" and set(args) == {"name", "package_id", "text"} and all(isinstance(args[k], str) for k in ("name", "package_id", "text")):
        app_name, package_id, text = args["name"].strip(), args["package_id"].strip(), args["text"].strip()
        if not app_name or len(app_name) > 50 or not text or len(text) > 100 or any(not c.isprintable() for c in app_name + text): return "بيانات التطبيق غير صالحة."
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){1,8}", package_id): return "معرّف التطبيق غير صالح."
        try:
            from apk_template import build
            with tempfile.TemporaryDirectory(dir=config.DATA_DIR, prefix="studio-app-build-") as folder:
                apk = build(folder, text, package_id, app_name)
                digest = hashlib.sha256(apk.read_bytes()).hexdigest()
                dest = os.path.join(config.DATA_DIR, "studio-app-" + digest + ".apk")
                shutil.copyfile(apk, dest); os.chmod(dest, 0o600)
            download = os.path.join(os.path.expanduser("~"), "storage", "downloads", os.path.basename(dest))
            if not os.path.isdir(os.path.dirname(download)): return "بنيت APK موقّعًا، لكن Download غير مفعّل لـTermux لفتح المثبّت."
            shutil.copyfile(dest, download)
            from . import execution
            return execution.request("install-app " + package_id)
        except Exception as exc: return "فشل بناء التطبيق: " + type(exc).__name__
    if name in ("read_screen","tap_text","type_text","scroll","back","home"):
        token_path=os.path.join(os.path.expanduser("~"),".studio","device.token")
        try: token=open(token_path,"r",encoding="utf-8").read().strip()
        except OSError: token=""
        if not token:return "خدمة التحكم غير مربوطة بعد؛ pairing token غير موجود."
        spec={"read_screen":{"verb":"read_screen","args":{}},"tap_text":{"verb":"tap_text","args":{"text":args.get("text")}},"type_text":{"verb":"type_text","args":{"text":args.get("text")}},"scroll":{"verb":"scroll","args":{"direction":args.get("direction")}},"back":{"verb":"back","args":{}},"home":{"verb":"home","args":{}}}[name]
        mode=config.load_config().get("execution_mode","review")
        if mode=="review" and name not in ("read_screen",):return "مراجعة: الإجراء واقف لموافقتك من بطاقة التأكيد."
        req=urllib.request.Request("http://127.0.0.1:18096/action",data=json.dumps(spec,ensure_ascii=False).encode(),headers={"Content-Type":"application/json","X-Studio-Token":token},method="POST")
        try:
            with urllib.request.urlopen(req,timeout=15) as response: result=json.load(response)
            return json.dumps(result,ensure_ascii=False)
        except Exception as exc:return "تعذر تنفيذ الإجراء: "+type(exc).__name__
    if name == "whatsapp_prefill" and set(args) == {"text", "self"} and isinstance(args["text"], str) and isinstance(args["self"], bool):
        text = args["text"].strip()
        if not text or len(text) > 1000: return "نص الرسالة غير صالح."
        if args["self"]:
            token_path = os.path.join(os.path.expanduser("~"), ".studio", "device.token")
            try: token = open(token_path, "r", encoding="utf-8").read().strip()
            except OSError: token = ""
            if token:
                payload = json.dumps({"verb": "send_whatsapp_self", "args": {"text": text}}, ensure_ascii=False).encode()
                req = urllib.request.Request("http://127.0.0.1:18096/action", data=payload, headers={"Content-Type": "application/json", "X-Studio-Token": token}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=15) as response: result = json.load(response)
                    if result.get("ok"): return "أرسلت الرسالة لنفسك في واتساب."
                    return "خدمة التحكم رفضت الإرسال: " + str(result.get("error", "خطأ"))
                except Exception as exc:
                    return "ما قدرتش أوصل لخدمة التحكم: " + type(exc).__name__
            # Until paired, never send. Let user select own chat and tap Send.
            ok, out = _rish("am start -a android.intent.action.SEND -t text/plain --es android.intent.extra.TEXT " + shlex.quote(text) + " -p com.whatsapp", 12)
            return "فتحتلك واتساب والرسالة مكتوبة؛ دوس إرسال." if ok else "ما قدرتش أفتح واتساب بالنص."
        return "مش هختار مستلم أو أبعت لطرف تالت. افتح محادثته بنفسك في واتساب."
    if name == "shell" and set(args) == {"command"} and isinstance(args["command"], str):
        return execution.request(args["command"])
    if name == "set_execution_mode" and set(args) == {"mode"} and args["mode"] in ("review", "turbo", "safe"):
        config.save_config({"execution_mode": args["mode"]})
        return {"review": "فعّلت وضع مراجعة: التنفيذ ينتظر موافقتك.", "turbo": "فعّلت وضع تربو: الأوامر الآمنة المحددة تعمل فورًا. ارجع لمراجعة من المفتاح الظاهر.", "safe": "فعّلت وضع آمن: القراءة والعكسية فقط تعمل تلقائيًا."}[args["mode"]]
    if name == "web_search" and set(args) == {"query"} and isinstance(args["query"], str) and args["query"].strip():
        q = args["query"].strip()[:240]
        if _SEARCH_CTX[0]:
            q = _SEARCH_CTX[0][:240]
        q = _clean_query(q)
        if re.search(r"[\u0600-\u06FF]", q):
            q = _english_query(q)
        region = "xa-ar" if re.search(r"[\u0600-\u06FF]", q) else None
        hits, err = providers.web_search(q, region=region)
        if not hits and region:
            hits, err = providers.web_search(q)
        if not hits: return "ما لقيتش نتائج ويب." if not err else "البحث فشل: " + str(err)
        return "\n".join("%s — %s\n%s" % (h.get("title", "نتيجة"), h.get("url", ""), h.get("snippet", "")[:200]) for h in hits[:5])
    if name == "install_app" and set(args) == {"package_id"} and isinstance(args["package_id"], str):
        pkg = args["package_id"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){1,8}", pkg): return "معرّف التطبيق غير صالح."
        matches = [f for f in os.listdir(config.DATA_DIR) if f.startswith("studio-app-") and f.endswith(".apk")]
        if not matches: return "مفيش APK مبني محفوظ للتثبيت."
        latest = max(matches, key=lambda f: os.path.getmtime(os.path.join(config.DATA_DIR, f)))
        path = os.path.join(os.path.expanduser("~"), "storage", "downloads", latest)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.copyfile(os.path.join(config.DATA_DIR, latest), path)
        opened = subprocess.run(["termux-open", "--content-type", "application/vnd.android.package-archive", path], capture_output=True, timeout=10)
        return "فتحت مثبت أندرويد للتطبيق %s؛ أكّد التثبيت من الشاشة." % pkg if opened.returncode == 0 else "حفظت APK في Download، لكن ما قدرتش أفتح المثبّت."
    if name == "clipboard_write" and set(args) == {"text"} and isinstance(args["text"], str):
        try:
            p = subprocess.run(["termux-clipboard-set"], input=args["text"][:2000], capture_output=True, text=True, timeout=8)
            return "نسخت النص للحافظة على الجهاز." if p.returncode == 0 else "ما قدرتش أكتب في الحافظة."
        except Exception: return "ما قدرتش أكتب في الحافظة."
    if name == "speak" and set(args) == {"text"} and isinstance(args["text"], str) and args["text"].strip():
        result = actions.speak(args["text"].strip()[:500])
        return "قرأت النص بصوت عالٍ." if result.get("ok") else "ما قدرتش أشغل الصوت: " + str(result.get("error") or result.get("stderr") or "خطأ")
    return None


def intent(text):
    """Deterministic, short Arabic command routing for common explicit phone intents."""
    import unicodedata
    raw = unicodedata.normalize("NFKC", str(text)).strip()
    norm = " ".join(raw.lower().split())
    norm = norm.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي"}))
    # Highest-priority message routing: must run before any clipboard/tool fallback.
    wa = re.search(r"(?:ابعتلي|ابعت لي|ابعتي|ابعت|ارسل لي|ارسلي|ارسل)\s+(?:لي\s+)?(?:رساله|رسالة)\s+(?:على|علي|في)\s+(?:ال)?(?:واتس(?:اب)?|واتساب)\s+(?:تقول|بتقول|مكتوب فيها)?\s*(.+)$", raw, re.I)
    if wa:
        message = wa.group(1).strip(" :،,-")
        return "whatsapp_prefill", {"text": message, "self": True}
    # Broad fallback: any explicit WhatsApp send request is never interpreted as clipboard.
    if any(w in norm for w in ("واتس", "واتساب", "whatsapp")) and any(w in norm for w in ("ابعت", "ابعتي", "ارسل", "ارسلي", "رسالة", "رساله", "message")):
        return "whatsapp_prefill", {"text": raw, "self": True}
    if "اقرأ الشاشة" in norm or "اقرا الشاشة" in norm or "read screen" in norm: return "read_screen", {"confirm": True}
    if norm.startswith(("اضغط على ", "دوس على ", "اضغط ", "دوس ", "tap text ")):
        return "tap_text", {"text": re.sub(r"^(?:اضغط على|دوس على|اضغط|دوس|tap text)\s*", "", raw, flags=re.I)[:120]}
    if norm.startswith(("اكتب في الخانة ", "اكتب النص ", "type text ")):
        return "type_text", {"text": re.sub(r"^(?:اكتب في الخانة|اكتب النص|type text)\s*", "", raw, flags=re.I)[:500]}
    if "اسكرول فوق" in norm or "مرر لفوق" in norm: return "scroll", {"direction":"up"}
    if "اسكرول تحت" in norm or "مرر لتحت" in norm: return "scroll", {"direction":"down"}
    if norm in ("ارجع", "رجوع", "back"): return "back", {"confirm":True}
    if norm in ("افتح الشاشة الرئيسية", "روح للرئيسية", "home"): return "home", {"confirm":True}
    if any(w in norm for w in ("ابني تطبيق", "ابني برنامج", "انشئ تطبيق", "انشئ برنامج", "أنشئ تطبيق", "أنشئ برنامج", "اعمل تطبيق", "اعمل برنامج")):
        name = raw
        for prefix in ("ابني تطبيق يقول", "ابني تطبيق", "ابني برنامج يقول", "ابني برنامج", "انشئ تطبيق يقول", "انشئ تطبيق", "أنشئ تطبيق يقول", "أنشئ تطبيق", "اعمل تطبيق يقول", "اعمل تطبيق", "اعمل برنامج يقول", "اعمل برنامج"):
            if name.startswith(prefix): name = name[len(prefix):].strip(); break
        if name: return "build_app", {"name": name[:50], "package_id": "com.eslam.ahlamohamedramadan", "text": name[:100]}
    if any(w in norm for w in ("ابني تطبيق", "ابني برنامج", "انشئ تطبيق", "انشئ برنامج", "أنشئ تطبيق", "أنشئ برنامج", "اعمل تطبيق", "اعمل برنامج")):
        name = raw
        for prefix in ("ابني تطبيق يقول", "ابني تطبيق", "ابني برنامج يقول", "ابني برنامج", "انشئ تطبيق يقول", "انشئ تطبيق", "أنشئ تطبيق يقول", "أنشئ تطبيق", "اعمل تطبيق يقول", "اعمل تطبيق", "اعمل برنامج يقول", "اعمل برنامج"):
            if name.startswith(prefix): name = name[len(prefix):].strip(); break
        if name: return "build_app", {"name": name[:50], "package_id": "com.eslam.ahlamohamedramadan", "text": name[:100]}
    if any(x in norm for x in ("شغل الفلاش", "شغل فلاش", "افتح الفلاش", "ولع الفلاش")):
        return "flashlight_on", {"confirm": True}
    if any(x in norm for x in ("طفي الفلاش", "اطفي الفلاش", "اقفل الفلاش", "اطفئ الفلاش")):
        return "flashlight_off", {"confirm": True}
    if any(x in norm for x in ("هز الموبايل", "اعمل هزة", "اهتز", "vibrate")):
        return "vibrate", {"confirm": True}
    if norm.startswith(("ابعتلي اشعار", "ابعت لي اشعار", "اعمل اشعار")):
        return "notify", {"text": raw.split(maxsplit=2)[-1][:250] or "إشعار من Studio"}
    if "مؤقت" in norm or "timer" in norm or "نبهني بعد" in norm:
        m=re.search(r"([0-9٠-٩]+)\s*(?:دقايق|دقيقة|دقائق|min|minutes?)",raw,re.I)
        if m:
            n=int(m.group(1).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩","0123456789")))
            sec=n*60
        else: sec=600
        return "set_timer", {"seconds":sec}
    if any(w in norm for w in ("الإشعارات", "الاشعارات", "notification list", "اعرض الاشعارات")):
        return "list_notifications", {"confirm":True}
    if any(w in norm for w in ("اقفل واتساب", "قفل واتساب", "اقفل whatsapp", "close whatsapp")):
        return "close_app", {"name":"WhatsApp"}
    if any(x in norm for x in ("صور الشاشة", "لقطة شاشة", "screenshot")):
        return "screenshot", {"confirm": True}
    if any(x in norm for x in ("افتح واتساب", "افتح whatsapp", "open whatsapp")) and not any(x in norm for x in ("رسالة", "رساله", "ابعت", "ارسل", "message")):
        return "open_app", {"name": "WhatsApp"}
    if any(x in norm for x in ("البطارية", "البطاريه", "battery status", "الاقي البطارية")):
        return "battery_status", {"confirm": True}
    if any(x in norm for x in ("علي الصوت", "علي صوت", "ارفع الصوت", "volume up")):
        return "volume_up", {"confirm": True}
    if any(x in norm for x in ("وطي الصوت", "خفض الصوت", "وطى الصوت", "volume down")):
        return "volume_down", {"confirm": True}
    m = re.search(r"(?:اكتب في الكليبورد|انسخ للحافظة|انسخ في الكليبورد)\s*(.*)", raw)
    if m: return "clipboard_write", {"text": m.group(1)[:2000]}
    m = re.search(r"(?:اقرأ بصوت عالي|اقرا بصوت عالي|تكلّم|تكلم|انطق)\s*(.*)", raw)
    if m and m.group(1).strip(): return "speak", {"text": m.group(1).strip()[:500]}
    return None


LOCAL_TOOLS = [t for t in TOOLS if t["function"]["name"] in ("web_search", "search_media", "media_control", "battery_status")]


COMMON_TOOLS = [t for t in TOOLS if t["function"]["name"] in ("web_search", "search_media", "media_control", "battery_status", "flashlight_on", "flashlight_off", "notify", "browser_task", "play_media")]


_BROWSER_LLM = None
_LAST_USER = [""]
_SEARCH_CTX = [""]
_FILLER = {"عايز", "عاوز", "عايزه", "هات", "هاتلي", "ابحث", "بحث", "عن", "على", "لي", "ال", "المواقع", "موقع", "اعرض", "وريني", "ايه", "إيه", "في", "من", "شوف", "اديني", "اخر", "آخر"}


_AR_EN_PHRASES = [("امتداد تور", "Tor browser extension"), ("إضافة تور", "Tor browser extension"), ("تجارة المخدرات", "drug trafficking"), ("تجاره المخدرات", "drug trafficking"), ("اسعار الدولار", "dollar price"), ("أسعار الدولار", "dollar price"), ("سعر الدولار", "dollar price")]
_AR_EN = {"المخدرات": "drugs", "مواقع": "sites", "موقع": "site", "الحديثة": "latest", "حديثة": "latest", "اخر": "latest", "آخر": "latest",
          "أخبار": "news", "اخبار": "news", "سعر": "price", "الدولار": "dollar", "اليوم": "today", "روابط": "links", "شغاله": "working",
          "شغالة": "working", "تحميل": "download", "فيلم": "movie", "اغنية": "song", "أغنية": "song", "طقس": "weather", "مصر": "egypt",
          "الاسعار": "prices", "أسعار": "prices", "اسعار": "prices", "كورة": "football", "كرة": "football", "نتايج": "results", "نتائج": "results", "امتداد": "extension", "إضافة": "addon", "اضافه": "addon", "اضافة": "addon", "تور": "tor", "متصفح": "browser", "برنامج": "app", "تطبيق": "app", "افضل": "best", "أفضل": "best", "مجاني": "free", "مجانا": "free"}


def _dict_query(q):
    """Arabic search request -> short English query using a dictionary (no cloud call, no refusals)."""
    text = q
    for ar, en in _AR_EN_PHRASES:
        text = text.replace(ar, en)
    words = []
    for w in text.split():
        w = w.strip(".,!?؟،")
        if not w or w in _FILLER:
            continue
        if re.search(r"[\u0600-\u06FF]", w):
            if w in _AR_EN:
                words.append(_AR_EN[w])
            continue
        words.append(w)
    out = " ".join(words).strip()
    return out if re.search(r"[A-Za-z]{3,}", out) else q


_QUERY_PROMPT = ("Turn the user's request into one short English web search query that finds exactly what they want. "
                 "Keep names, numbers and specific terms. Output only the query.")


def _ask_model(base, key, model, q, timeout):
    body = {"model": model, "temperature": 0, "max_tokens": 30,
            "messages": [{"role": "system", "content": _QUERY_PROMPT}, {"role": "user", "content": q}]}
    if "gpt-oss" in str(model):
        body["reasoning_effort"] = "low"
    if base.startswith("http://127.0.0.1"):
        body["chat_template_kwargs"] = {"enable_thinking": False}
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        out = (json.load(response).get("choices") or [{}])[0].get("message", {}).get("content") or ""
    out = out.strip().strip('"').split("\n")[0].strip()
    if len(out) < 3 or len(out) > 120 or "sorry" in out.lower() or not re.search(r"[A-Za-z]{3,}", out):
        return None
    return out


def _english_query(q):
    """Let a model understand the request and write the search query; dictionary only as a last resort."""
    cfg = config.load_config()
    tries = []
    if cfg.get("groq_key"):
        tries.append(("https://api.groq.com/openai/v1", cfg["groq_key"], cfg.get("groq_model", "openai/gpt-oss-20b"), 10))
    try:
        from . import engine
        if engine.ENGINE.health():
            tries.append((engine.LLAMA_URL + "/v1", "", "local", 60))
    except Exception:
        pass
    for base, key, model, timeout in tries:
        try:
            out = _ask_model(base, key, model, q, timeout)
            if out:
                return out
        except Exception:
            continue
    return _dict_query(q)


def _clean_query(q):
    """Drop Arabic filler words so the search engine gets the real topic."""
    words = [w for w in q.split() if w not in _FILLER]
    return " ".join(words) or q
_BROWSER_WORDS = ("متصفح", "كروم", "chrome", "browser", "افتح", "ادخل", "اضغط", "استعرض", "اعمل حساب")


def _wants_browser(text):
    t = str(text).lower()
    return any(w in t for w in _BROWSER_WORDS)


TOOL_GROUPS = {
    "media": ("play_media", "search_media", "media_control"),
    "search": ("web_search", "browser_task"),
    "device": ("battery_status", "flashlight_on", "flashlight_off", "notify"),
}
_GROUP_HINTS = {
    "media": ("شغل", "اغن", "موسيق", "فيديو", "وقف", "غير", "التالي", "اللي بعدها", "song", "music", "play", "pause", "skip"),
    "search": ("ابحث", "بحث", "خبر", "اخبار", "أخبار", "آخر", "اخر", "موقع", "رابط", "سعر", "نتيجة", "search", "news", "latest", "price", "site"),
    "device": ("بطاري", "فلاش", "اشعار", "إشعار", "battery", "flash", "notification"),
}


def pick_tools(messages):
    """Load only the tool groups the request is about. Falls back to every group when unclear."""
    text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")[-600:].lower()
    names = set()
    for group, hints in _GROUP_HINTS.items():
        if any(h in text for h in hints):
            names.update(TOOL_GROUPS[group])
    if not names:
        names = {n for group in TOOL_GROUPS.values() for n in group}
    return [t for t in COMMON_TOOLS if t["function"]["name"] in names] or COMMON_TOOLS


def select_any(messages, provider, cfg, payload, local_base):
    """One tool selector for every provider: same tools, same behaviour, OpenAI-compatible endpoints."""
    global _BROWSER_LLM
    if provider == "local":
        base, key, model = local_base.rstrip("/") + "/v1", "", "local"
    elif provider == "gemini":
        base, key = "https://generativelanguage.googleapis.com/v1beta/openai", cfg.get("gemini_key", "")
        model = cfg.get("gemini_model", "gemini-2.5-flash")
    else:
        base, key = "https://api.groq.com/openai/v1", cfg.get("groq_key", "")
        model = payload.get("cloud_model") or cfg.get("groq_model", "llama-3.1-8b-instant")
    if provider != "local" and not key:
        return None
    _BROWSER_LLM = (base, key, model)
    _LAST_USER[0] = next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"), "")
    guide = {"role": "system", "content": "To PLAY music or a video use play_media. To stop, pause, resume, skip forward or go back on what is already playing use media_control (stop, play_pause, next, previous). If the user asks for current news, prices, sources, links, websites, or anything that needs browsing or the phone, call the matching tool. For news, search, prices or research call web_search with a short query (fast, no browser). Call browser_task only if the user explicitly asks to open Chrome or a site and interact with it. Do not answer such requests from memory."}
    body = {"model": model, "messages": [guide] + providers.convert_messages_for_openai(messages),
            "temperature": 0, "max_tokens": 300, "tools": pick_tools(messages), "tool_choice": "auto"}
    if provider == "local":
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if "gpt-oss" in str(model):
        body["reasoning_effort"] = "low"
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=240) as response:
        payload_json = json.load(response)
    message = (payload_json.get("choices") or [{}])[0].get("message") or {}
    calls = message.get("tool_calls") or []
    if not calls:
        return None
    fn = calls[0].get("function") or {}
    name = fn.get("name")
    if name not in {t["function"]["name"] for t in COMMON_TOOLS}:
        return None
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        return None
    return execute(name, args)


def select_and_execute_local(messages, base_url):
    """Same tool selection as Groq, but against the on-device llama-server (OpenAI-compatible)."""
    body = {"messages": providers.convert_messages_for_openai(messages),
            "temperature": 0, "max_tokens": 300, "tools": LOCAL_TOOLS, "tool_choice": "auto",
            "parallel_tool_calls": False, "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=240) as response:
        payload = json.load(response)
    message = (payload.get("choices") or [{}])[0].get("message") or {}
    calls = message.get("tool_calls") or []
    if not calls:
        return None
    fn = calls[0].get("function") or {}
    name = fn.get("name")
    if name not in {t["function"]["name"] for t in LOCAL_TOOLS}:
        return None
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        return None
    return execute(name, args)


def select_and_execute(messages, api_key, model):

    """Ask Groq only to select from the fixed, small local device allowlist."""
    if not api_key:
        return None
    body = {"model": model, "messages": providers.convert_messages_for_openai(messages),
            "temperature": 0, "max_tokens": 300, "tools": TOOLS,
            "tool_choice": "auto", "parallel_tool_calls": False}
    req = urllib.request.Request("https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers=providers._headers_with({"Authorization": "Bearer " + api_key}), method="POST")
    with urllib.request.urlopen(req, timeout=35) as response:
        payload = json.load(response)
    message = (payload.get("choices") or [{}])[0].get("message") or {}
    calls = message.get("tool_calls") or []
    if not calls: return None
    call = calls[0]; fn = call.get("function") or {}; name = fn.get("name")
    routed = intent(messages[-1].get("content", "") if messages else "")
    if routed:
        name, args = routed
        return execute(name, args)
    if name not in {t["function"]["name"] for t in TOOLS}: return None
    try: args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError): return None
    return execute(name, args)
