"""The private Telegram bot, as one part of the merged program.

Same commands, same replies, same locks. What changed is where it gets things from: the one
engine manager instead of its own llama-server, the one config store instead of its own writer,
and the one log instead of ~/telegram.log.
"""

import base64
import hmac
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from . import actions, config, engine, logs, providers, system

HOME = config.HOME_DIR
TOKEN_FILE = os.environ.get("PROAI_TOKEN_FILE") or os.path.join(HOME, ".ai-service", "token")
PASS_FILE = os.environ.get("PROAI_PASS_FILE") or os.path.join(HOME, ".config", "instinct", "sh_pass")
TELEGRAM_API = os.environ.get("PROAI_TELEGRAM_API", "https://api.telegram.org")
OWNER = int(os.environ.get("PROAI_TELEGRAM_OWNER", "785499799"))

UNLOCK_WINDOW = 900
MODE_NAMES = ("local", "gemini", "gemini-cli", "openai", "openrouter")
MODE_HELP = "المزود الحالي: %s\nالاختيارات: local | gemini | gemini-cli | openai | openrouter"
LOCKED_MSG = "مقفول. ابعت /unlock <عبارة المرور> الأول. الصلاحية 15 دقيقة بعد كل فتح."

PERSONAS = {
    "chat": "You are a helpful, intelligent assistant like ChatGPT and Gemini. Reply in the user's language (Arabic or English) clearly and concisely.",
    "code": "You are a Senior Software Architect. Write clean, production-grade code with concise explanations.",
    "android": "You are an Android 16, HyperOS, ADB, and Termux Linux specialist. Give exact, safe commands.",
    "summarize": "You are an expert editor and translator. Summarize clearly into bullet points or translate naturally.",
}


def norm_mode(text):
    """Forgiving: gemini_cli, Gemini-CLI, gemini cli all become gemini-cli."""
    return re.sub(r"[\s_\-]+", "-", (text or "").strip().lower())


class Bot(object):
    def __init__(self):
        self.provider = "local"
        self.web_mode = "auto"
        self.persona = "chat"
        self.agent_mode = False
        self.pending_cmd = None
        self.unlocked_until = 0.0
        self.history = []
        self.token = None
        self.offset = 0

    # --- unlock gate -----------------------------------------------------
    def _passphrase(self):
        """The passphrase as set on the phone. Never logged, never echoed."""
        try:
            with open(PASS_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return None

    def unlock_seconds_left(self):
        left = int(self.unlocked_until - time.time())
        return left if left > 0 else 0

    def unlocked(self):
        return self.unlock_seconds_left() > 0

    # --- model control ---------------------------------------------------
    def switch_model(self, model_path):
        cfg = config.load_config()
        ok, reason = engine.ENGINE.start(
            model_path,
            ctx=cfg.get("ctx_size") or engine.CTX_DEFAULT,
            threads=cfg.get("threads") or engine.THREADS_DEFAULT,
            ngl=cfg.get("gpu_layers") or 0,
            wait_seconds=25,
        )
        name = os.path.basename(model_path)
        if ok:
            self.provider = "local"
            return True, "تم تشغيل النموذج المحلي: %s" % name
        if reason == "missing_binary":
            return False, "ملف llama-server غير موجود."
        return False, "بدأ تحميل %s لكنه لم يجهز بعد؛ جرب /status بعد ثواني." % name

    def pick_model(self, arg):
        models = engine.discover_models()
        if arg.isdigit() and 1 <= int(arg) <= len(models):
            return models[int(arg) - 1]
        return next((m for m in models if arg.lower() in m["name"].lower()), None)

    # --- Gemini CLI ------------------------------------------------------
    def ask_gemini_cli(self, prompt):
        """Answer through the Gemini CLI on this device, headless. No API key handled here."""
        cli = shutil.which("gemini") or os.path.join(actions.BIN_DIR, "gemini")
        if not os.path.isfile(cli):
            return "Gemini CLI غير موجود على الجهاز."
        model = (config.load_config().get("gemini_cli_model") or "gemini-3.5-flash-lite").strip()
        cmd = [cli, "--skip-trust", "-m", model, "-p", prompt, "-o", "text"]
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=150, cwd=HOME)
        except subprocess.TimeoutExpired:
            return "Gemini CLI ما ردش خلال 150 ثانية. جرب سؤال أقصر."
        except FileNotFoundError:
            return "Gemini CLI غير موجود على الجهاز."
        out = clean_cli_output(r.stdout)
        err = clean_cli_output(r.stderr)
        blob = (out + " " + err).lower()
        if r.returncode != 0 or not out:
            if "503" in blob or "high demand" in blob:
                return "موديل Gemini مشغول دلوقتي (503). جرب تاني بعد شوية."
            return "Gemini CLI رجع خطأ:\n" + ((err or out or "بدون تفاصيل")[:600])
        return out

    def cli_check(self):
        t0 = time.time()
        r = self.ask_gemini_cli("Reply with exactly one word: OK")
        dt = time.time() - t0
        ok = "OK" in (r or "").upper()
        return ("Gemini CLI: " + ("شغال" if ok else "فيه مشكلة") +
                "\nالرد: " + (r or "")[:150] +
                "\nالوقت: " + ("%.1f" % dt) + " ثانية")

    # --- agent mode ------------------------------------------------------
    def propose_command(self, task):
        directive = (
            "You are a Termux agent on Android. Propose exactly ONE shell command for the task. "
            "Answer in exactly two lines and nothing else:\n"
            "COMMAND: <one single command>\n"
            "PURPOSE: <why, in Arabic, one short line>"
        )
        raw = self.ask_ai(directive + "\n\nTask: " + task)
        cmd, purpose = parse_proposal(raw)
        if not cmd:
            return "ماقدرتش أستخرج أمر من الرد:\n" + actions.redact(raw)[:600]
        self.pending_cmd = cmd
        warn = ""
        if re.search(r"&&|\|\||;|\||\n", cmd):
            warn = "\n\n⚠️ الأمر فيه أكتر من خطوة. راجعه كويس قبل الموافقة."
        return ("أمر مقترح:\n\n  " + actions.redact(cmd) + "\n\nالسبب: " + actions.redact(purpose or "غير محدد") + warn +
                "\n\nللموافقة اكتب: تمام\nللإلغاء اكتب: الغاء\nمافيش حاجة هتتنفذ غير بعد موافقتك.")

    # --- answers ---------------------------------------------------------
    def ask_ai(self, prompt, force_web=False, image_b64=None):
        cfg = config.load_config()
        if prompt and not image_b64 and self.provider in ("local", "groq", "gemini"):
            try:
                from . import core
                tool_reply = core.route(self.history[-6:] + [{"role": "user", "content": prompt}], self.provider, {}, cfg)
                if tool_reply:
                    self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": tool_reply}])
                    if len(self.history) > 16:
                        del self.history[:-16]
                    return tool_reply
            except Exception as exc:
                logs.log("bot", "tool route failed: %s" % type(exc).__name__)
        sys_txt = PERSONAS.get(self.persona, PERSONAS["chat"])
        if cfg.get("custom_system_prompt"):
            sys_txt += "\n[User Instructions]: %s" % cfg["custom_system_prompt"]
        if self.provider == "local":
            sys_txt += " /no_think"
        sys_txt += (
            "\n[Agent Environment: Termux on Android (POCO X8 Pro). "
            "Available Phone Tools: termux-torch on, termux-torch off, termux-battery-status, termux-toast, "
            "termux-vibrate, termux-volume, termux-wifi-connectioninfo, gemini --yolo. "
            "To execute ANY command on the phone, include [[RUN: <command>]] on its own line.]"
        )
        workflows = system.load_system()["n8n"]["workflows"]
        if workflows:
            sys_txt += ("\n[Local n8n workflows you can trigger: " + ", ".join(sorted(workflows)) +
                        ". When the request is one of these workflows, include [[N8N: <name>]] on its own line.]")

        sources = []
        do_web = force_web or (self.web_mode == "on") or (
            self.web_mode == "auto" and providers.should_auto_search(prompt, providers.BOT_SEARCH_TRIGGERS))
        if do_web and prompt:
            sources, _err = providers.web_search(prompt, max_results=4)
            if sources:
                ctx = "\n".join("[%d] %s: %s (%s)" % (i + 1, h["title"], h["snippet"], h["url"]) for i, h in enumerate(sources))
                sys_txt += "\n\n[Live Web Search Results:\n%s\nCite sources as [1], [2] when helpful.]" % ctx

        msgs = [{"role": "system", "content": sys_txt}] + self.history[-8:]
        if image_b64 and self.provider in ("gemini", "openai", "openrouter"):
            msgs.append({"role": "user", "content": [{"type": "text", "text": prompt},
                                                     {"type": "image_url", "image_url": {"url": image_b64}}]})
        else:
            msgs.append({"role": "user", "content": prompt})

        try:
            if self.provider == "local":
                if not engine.ENGINE.health():
                    return "المحرك المحلي متوقف. استخدم /models ثم /use 1 لتشغيل موديل، أو /mode gemini للأونلاين."
                engine.ENGINE.begin_request()
                try:
                    res = providers.local_chat(msgs)
                finally:
                    engine.ENGINE.end_request()
                ans = providers.visible_answer(res)
            elif self.provider == "gemini":
                key = cfg.get("gemini_key", "")
                if not key:
                    return "مفتاح Gemini غير موجود. ابعت:\n/setkey gemini YOUR_API_KEY"
                model = cfg.get("gemini_model") or "gemini-3.5-flash-lite"
                res = providers.post_json(
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    {"model": model, "messages": msgs, "temperature": 0.6},
                    {"Authorization": "Bearer %s" % key},
                )
                ans = providers.visible_answer(res)
            elif self.provider == "gemini-cli":
                if image_b64:
                    return "وضع gemini-cli ما بيدعمش الصور. حوّل لـ /mode gemini عشان تحلل صورة."
                return self.ask_gemini_cli(self.build_cli_prompt(prompt, sys_txt))
            elif self.provider == "openai":
                key = cfg.get("openai_key", "")
                if not key:
                    return "مفتاح OpenAI غير موجود. ابعت:\n/setkey openai YOUR_API_KEY"
                model = cfg.get("openai_model") or "gpt-4o-mini"
                res = providers.post_json(
                    "https://api.openai.com/v1/chat/completions",
                    {"model": model, "messages": msgs, "temperature": 0.6},
                    {"Authorization": "Bearer %s" % key},
                )
                ans = providers.visible_answer(res)
            elif self.provider == "openrouter":
                key = cfg.get("openrouter_key", "")
                if not key:
                    return "مفتاح OpenRouter غير موجود. ابعت:\n/setkey openrouter YOUR_API_KEY"
                model = cfg.get("openrouter_model") or "deepseek/deepseek-chat-v3-0324:free"
                res = providers.post_json(
                    "https://openrouter.ai/api/v1/chat/completions",
                    {"model": model, "messages": msgs, "temperature": 0.6},
                    {"Authorization": "Bearer %s" % key,
                     "HTTP-Referer": "http://localhost:8090", "X-Title": "ProAI Telegram"},
                )
                ans = providers.visible_answer(res)
            else:
                return "مزود غير معروف: %s" % self.provider
        except urllib.error.HTTPError as e:
            return "خطأ API (%s): %s" % (e.code, e.read().decode("utf-8", errors="ignore")[:200])
        except Exception as e:
            return "خطأ اتصال: %s" % e

        # Run any workflow the model asked for, and put the result where the marker was
        wf_names = re.findall(r"\[\[N8N:\s*([^\]\s]+)\s*\]\]", ans or "")
        if wf_names:
            ans = re.sub(r"\[\[N8N:[^\]]*\]\]", "", ans).strip()
            blocks = []
            for wf in wf_names[:2]:
                ok, text = system.run_workflow(wf)
                blocks.append(("\u2705 " if ok else "\u26a0\ufe0f ") + text)
            ans = (ans + "\n\n[نتيجة n8n]:\n" + "\n\n".join(blocks)).strip()

        # Execute any [[RUN: ...]] commands returned by the AI
        run_cmds = re.findall(r"\[\[RUN:\s*(.+?)\]\]", ans)
        if run_cmds:
            exec_logs = []
            for cmd in run_cmds[:3]:
                out, rc = actions.run_shell(cmd.strip(), timeout=30, max_out=500)
                exec_logs.append("$ %s\n%s" % (cmd.strip(), out if out else "exit %s" % rc))
            ans += "\n\n[نتيجة التنفيذ]:\n" + "\n".join(exec_logs)

        self.history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": ans}])
        if len(self.history) > 16:
            del self.history[:-16]
        if sources:
            ans += "\n\nالمصادر:\n" + "\n".join("[%d] %s - %s" % (i + 1, s["title"], s["url"]) for i, s in enumerate(sources[:3]))
        return ans

    def workflow_list(self):
        sysmap = system.load_system()
        workflows = sysmap["n8n"]["workflows"]
        if not workflows:
            return "مفيش أي workflow متسجل. ضيفه في إعدادات النظام (system.n8n.workflows)."
        lines = ["الـworkflows المتاحة:"]
        for name in sorted(workflows):
            lines.append("- %s (webhook: %s)" % (name, workflows[name]["path"]))
        lines.append("\nللتشغيل: /n8n " + sorted(workflows)[0])
        if not sysmap["n8n"].get("enabled", True):
            lines.append("\nملاحظة: n8n متوقف في الإعدادات.")
        return "\n".join(lines)

    def workflow_reply(self, name):
        ok, text = system.run_workflow(name)
        if not ok:
            return text
        return "شغّلت الـworkflow: %s\n\nالناتج:\n%s" % (name, text)

    def build_cli_prompt(self, prompt, sys_txt):
        """The CLI gets one self-contained prompt: instructions, recent turns, then the message."""
        parts = []
        if sys_txt:
            parts.append("[Context]\n" + sys_txt)
        hist = []
        for m in self.history[-8:]:
            role = "User" if m.get("role") == "user" else "Assistant"
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
            content = str(content or "").strip()
            if content:
                hist.append(role + ": " + content)
        if hist:
            parts.append("[Recent conversation]\n" + "\n".join(hist))
        parts.append("[Current message]\n" + prompt)
        return "\n\n".join(parts)

    # --- commands --------------------------------------------------------
    def handle_command(self, text, image_b64=None):
        t = text.strip()
        if t in ("تمام", "👍", "تم") and self.pending_cmd:
            if not self.unlocked():
                return LOCKED_MSG + "\nالأمر لسه محفوظ. بعد /unlock ابعت «تمام» تاني."
            _cmd = self.pending_cmd
            self.pending_cmd = None
            return actions.shell_report(_cmd)
        if t.lower() in ("الغاء", "إلغاء", "cancel") and self.pending_cmd:
            self.pending_cmd = None
            return "تم إلغاء الأمر، مافيش حاجة اتنفذت."

        if t in ("/start", "/help"):
            return (
                "أوامر البوت الموحد (محلي + سحابة):\n"
                "/mode local | gemini | gemini-cli | openai | openrouter — التبديل بين المحلي والأونلاين\n"
                "/models — عرض موديلات الجهاز\n"
                "/use <رقم> — تشغيل موديل محلي\n"
                "/stop — إيقاف الموديل المحلي وتفريغ الرام\n"
                "/setkey gemini|openai|openrouter <KEY> — حفظ مفتاح API\n"
                "/web auto | on | off — البحث التلقائي في النت\n"
                "/search <سؤال> — بحث مباشر في النت\n"
                "/persona chat | code | android | summarize — تغيير الشخصية\n"
                "/custom <تعليمات> — تعليمات مخصصة دائمة\n"
                "/status — حالة البوت والمحرك\n"
                "/clear — مسح المحادثة\n"
                "/sh <أمر> — تنفيذ أمر في تيرمكس وإرجاع الناتج ورمز الخروج\n"
                "/vibrate — هزة قصيرة للجوال\n"
                "/n8n — عرض الـworkflows المتاحة\n"
                "/n8n <اسم> — تشغيل workflow على n8n وإرجاع النتيجة\n"
                "/agent on | off — وضع الوكيل: كل أمر بيتعرض قبل تنفيذه\n"
                "/unlock <عبارة المرور> — فتح /sh و /agent لمدة 15 دقيقة\n"
                "/lock — قفلهم فوراً\n"
                "/start-ai <رقم> — تشغيل موديل محلي\n"
                "/stop-ai — إيقاف الموديل المحلي\n"
                "/cli-check — اختبار Gemini CLI"
            )
        if t in ("/clear", "/reset"):
            self.history.clear()
            return "تم مسح سجل المحادثة."
        if t == "/stop":
            engine.ENGINE.stop("bot /stop")
            return "تم إيقاف المحرك المحلي وتفريغ الرام."
        if t.startswith("/unlock"):
            arg = t[7:].strip()
            if not arg:
                return "الاستخدام: /unlock <عبارة المرور>"
            secret = self._passphrase()
            if secret is None:
                return ("مفيش عبارة مرور مضبوطة على الجهاز، فـ /sh و /agent مقفولين.\n"
                        "اضبطها في تيرمكس:\n"
                        "mkdir -p ~/.config/instinct && printf '%s' 'عبارتك' > ~/.config/instinct/sh_pass && chmod 600 ~/.config/instinct/sh_pass")
            if hmac.compare_digest(arg.encode("utf-8"), secret.encode("utf-8")):
                self.unlocked_until = time.time() + UNLOCK_WINDOW
                actions.remember_secret(arg)
                return ("اتفتح. /sh و /agent شغالين لحد " +
                        time.strftime("%H:%M", time.localtime(self.unlocked_until)) +
                        "، وبعدها بيتقفلوا لوحدهم.")
            time.sleep(1.5)
            return "مقفول. عبارة المرور مش مطابقة."
        if t == "/lock":
            self.unlocked_until = 0.0
            self.pending_cmd = None
            return "اتقفل حالاً. /sh و /agent محتاجين /unlock تاني."
        if t in ("/n8n", "/wf"):
            return self.workflow_list()
        if t.startswith("/n8n ") or t.startswith("/wf "):
            name = t.split(None, 1)[1].strip()
            return self.workflow_reply(name)
        if t == "/vibrate":
            ok, err = actions.vibrate()
            if ok:
                return "تمت الهزة."
            if err == "Vibration requested too recently":
                return "استنى شوية. الهزة مسموحة مرة كل 10 ثواني."
            return "ما قدرتش أهز الجوال: %s" % err
        if t == "/mode":
            return MODE_HELP % self.provider

        if t.startswith("/mode "):
            m = norm_mode(t[6:])
            if m in MODE_NAMES:
                self.provider = m
                return "تم التحويل إلى: %s" % self.provider
            return MODE_HELP % self.provider
        if t.startswith("/setkey "):
            parts = t.split(None, 2)
            if len(parts) != 3 or parts[1].lower() not in ("gemini", "openai", "openrouter"):
                return "الاستخدام: /setkey gemini YOUR_KEY"
            actions.remember_secret(parts[2].strip())
            config.save_config({"%s_key" % parts[1].lower(): parts[2].strip()})
            return "تم حفظ مفتاح %s بنجاح." % parts[1].lower()
        if t.startswith("/persona "):
            p = t[9:].strip().lower()
            if p in PERSONAS:
                self.persona = p
                return "تم تغيير الشخصية إلى: %s" % self.persona
            return "الشخصيات المتاحة: chat, code, android, summarize"
        if t.startswith("/custom "):
            config.save_config({"custom_system_prompt": t[8:].strip()})
            return "تم حفظ التعليمات المخصصة."
        if t == "/models":
            ms = engine.discover_models()
            if not ms:
                return "لا توجد موديلات .gguf."
            active = engine.ENGINE.running_model()
            lines = ["الموديلات المحلية المتاحة:"]
            for i, m in enumerate(ms, 1):
                mark = " [نشط]" if active == m["name"] else ""
                lines.append("%d. %s (%s GB)%s" % (i, m["name"], m["size_gb"], mark))
            lines.append("\nللتشغيل: /use 1")
            return "\n".join(lines)
        if t.startswith("/use "):
            arg = t[5:].strip()
            chosen = self.pick_model(arg)
            if not chosen:
                return "الموديل غير موجود. اكتب /models"
            _, msg = self.switch_model(chosen["path"])
            return msg
        if t.startswith("/web "):
            w = t[5:].strip().lower()
            if w in ("auto", "on", "off"):
                self.web_mode = w
                return "وضع البحث: %s" % self.web_mode
            return "اختر: /web auto أو /web on أو /web off"
        if t == "/status":
            ok = engine.ENGINE.health()
            _left = self.unlock_seconds_left()
            _lock = ("مفتوح، باقي %d دقيقة" % (_left // 60 + 1)) if _left else "مقفول"
            n8n_state = "شغال" if system.n8n_up() else "متوقف"
            if system.N8N_STATE.get("managed") and system.n8n_up():
                n8n_state += " (Studio شغّله)"
            return ("المزود النشط: %s\nالمحرك المحلي: %s\nالموديل: %s\nالبحث: %s\nالشخصية: %s\nn8n: %s\n/sh: %s"
                    % (self.provider, "شغال" if ok else "متوقف",
                       engine.ENGINE.running_model() or "غير محدد", self.web_mode, self.persona,
                       n8n_state, _lock))
        if t.startswith("/search ") or t.startswith("ابحث "):
            q = re.sub(r"^(?:/search|ابحث)\s+", "", t).strip()
            return self.ask_ai(q, force_web=True) if q else "اكتب السؤال بعد /search"
        if t.startswith("/sh "):
            if not self.unlocked():
                return LOCKED_MSG
            return actions.shell_report(t[4:].strip())
        if t == "/sh":
            if not self.unlocked():
                return LOCKED_MSG
            return "اكتب الأمر بعد /sh، مثال: /sh ls ~"
        if t == "/agent on":
            self.agent_mode = True
            return "وضع الوكيل اتفعّل. أي رسالة عادية هتتحول لمهمة، وكل أمر هيظهرلك قبل التنفيذ وموافقتك مطلوبة."
        if t == "/agent off":
            self.agent_mode = False
            self.pending_cmd = None
            return "وضع الوكيل اتقفل. البوت رجع للشات العادي."
        if t == "/start-ai":
            return "اكتب: /start-ai <رقم> من قائمة /models"
        if t.startswith("/start-ai "):
            _arg = t[10:].strip()
            _ch = self.pick_model(_arg)
            if not _ch:
                return "الموديل غير موجود. اكتب /models"
            _, _msg = self.switch_model(_ch["path"])
            return _msg
        if t == "/stop-ai":
            engine.ENGINE.stop("bot /stop-ai")
            return "تم إيقاف الموديل المحلي وتفريغ الرام."
        if t in ("/cli-check", "/cli"):
            return self.cli_check()
        if not t.startswith("/") and norm_mode(t) in MODE_NAMES:
            self.provider = norm_mode(t)
            return "تم التحويل إلى: " + self.provider

        if not t.startswith("/"):
            wf = system.find_workflow_for_text(t)
            if wf:
                return self.workflow_reply(wf)

        if self.agent_mode and not t.startswith("/"):
            return self.propose_command(t)

        return self.ask_ai(t, image_b64=image_b64)

    # --- Telegram loop ---------------------------------------------------
    def _api(self, method, payload=None, timeout=40):
        url = "%s/bot%s/%s" % (TELEGRAM_API, self.token, method)
        if payload is None:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.load(resp)
        return providers.post_json(url, payload, timeout=timeout)

    def load_token(self):
        try:
            with open(TOKEN_FILE, encoding="utf-8") as f:
                self.token = f.read().strip()
        except OSError:
            self.token = None
        if self.token:
            actions.remember_secret(self.token)
        return self.token

    def poll_once(self):
        """One long-poll round. Returns the number of handled messages."""
        with urllib.request.urlopen(
                "%s/bot%s/getUpdates?offset=%d&timeout=30" % (TELEGRAM_API, self.token, self.offset),
                timeout=40) as resp:
            updates = json.load(resp)
        handled = 0
        for u in updates.get("result", []):
            self.offset = u["update_id"] + 1
            m = u.get("message", {})
            if m.get("from", {}).get("id") != OWNER or m.get("chat", {}).get("type") != "private":
                continue
            txt = m.get("text") or m.get("caption") or ""
            img_b64 = None
            if m.get("photo"):
                fid = m["photo"][-1]["file_id"]
                with urllib.request.urlopen("%s/bot%s/getFile?file_id=%s" % (TELEGRAM_API, self.token, fid), timeout=15) as fr:
                    fpath = json.load(fr)["result"]["file_path"]
                with urllib.request.urlopen("%s/file/bot%s/%s" % (TELEGRAM_API, self.token, fpath), timeout=20) as ir:
                    img_b64 = "data:image/jpeg;base64," + base64.b64encode(ir.read()).decode("ascii")
                if not txt:
                    txt = "اشرح ما في هذه الصورة."
            if not txt:
                continue
            if txt.startswith("/unlock"):
                try:
                    self._api("deleteMessage", {"chat_id": m["chat"]["id"], "message_id": m["message_id"]})
                except Exception:
                    pass
            ans = self.handle_command(txt, image_b64=img_b64)
            for i in range(0, len(ans), 4000):
                self._api("sendMessage", {"chat_id": m["chat"]["id"], "text": ans[i:i + 4000]})
            handled += 1
        return handled

    def run_forever(self):
        logs.log("bot", "Telegram bot polling as owner %s" % OWNER)
        while True:
            try:
                self.poll_once()
            except Exception as e:
                logs.log("bot", "loop error: %s: %s" % (type(e).__name__, e))
                time.sleep(5)


def parse_proposal(raw):
    if not raw:
        return None, ""
    txt = raw.strip()
    cmd, purpose = None, ""
    m = re.search(r"(?im)^\s*COMMAND\s*:\s*(.+)$", txt)
    if m:
        cmd = m.group(1).strip().strip("`").strip()
    else:
        m = re.search(r"```(?:bash|sh)?\s*\n(.+?)\n```", txt, re.S)
        if m:
            cmd = m.group(1).strip().splitlines()[0].strip()
        else:
            for line in txt.splitlines():
                ln = line.strip().lstrip("$").strip()
                if ln and not ln.lower().startswith(("purpose", "reason", "why", "السبب")):
                    cmd = ln
                    break
    pm = re.search(r"(?im)^\s*PURPOSE\s*:\s*(.+)$", txt)
    if pm:
        purpose = pm.group(1).strip()
    return (cmd or None), purpose


def clean_cli_output(text):
    if not text:
        return ""
    drop = (
        "Cannot find module", "node-pty", "Require stack", "requireStack",
        "Ripgrep is not available", "256-color", "MODULE_NOT_FOUND", "innerError",
    )
    keep = []
    for line in text.splitlines():
        t = line.rstrip()
        if not t.strip():
            continue
        if any(d in t for d in drop):
            continue
        st = t.lstrip()
        if st.startswith("at ") or st.startswith("- /data/") or st.startswith("code:"):
            continue
        keep.append(t)
    return "\n".join(keep).strip()


BOT = Bot()
