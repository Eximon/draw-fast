"""Free browser agent for the phone: reads the screen (uiautomator via Shizuku), decides one step at a time
with a free cloud model (Gemini/Groq) or the on-device model, and acts (tap, type, open, scroll, back).
Sensitive steps (pay, send, buy, delete, install, confirm) are never taken automatically."""
import json, os, re, subprocess, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

MAX_STEPS = 8
SENSITIVE = ("ادفع", "دفع", "شراء", "اشتري", "pay", "buy", "checkout", "send", "ارسل", "ابعت", "confirm", "تأكيد",
             "delete", "حذف", "install", "تثبيت", "sign in", "login", "تسجيل الدخول", "password", "كلمة السر")
UI_PATH = "/sdcard/proai-ui.xml"


def _trace(line):
    try:
        with open(os.path.expanduser("~/browser-agent.log"), "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%H:%M:%S ") + line + "\n")
    except OSError:
        pass


def _rish(cmd, timeout=25):
    return subprocess.run(["rish", "-c", cmd], capture_output=True, text=True, timeout=timeout)


def read_screen():
    """Compact list of visible, labelled or tappable elements: index, label, centre, flags.
    Parsed with a tolerant regex (uiautomator output can be truncated or contain stray text)."""
    import html
    _rish("uiautomator dump %s >/dev/null 2>&1" % UI_PATH)
    try:
        with open(UI_PATH, encoding="utf-8", errors="ignore") as handle:
            xml = handle.read()
    except OSError:
        xml = ""
    items = []
    for m in re.finditer(r"<node\b([^>]*)>", xml):
        attrs = dict((k, html.unescape(v)) for k, v in re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
        label = (attrs.get("text") or attrs.get("content-desc") or "").strip()
        clickable = attrs.get("clickable") == "true"
        editable = "EditText" in attrs.get("class", "")
        if not label and not clickable and not editable:
            continue
        nums = re.findall(r"\d+", attrs.get("bounds", ""))
        if len(nums) != 4:
            continue
        x1, y1, x2, y2 = map(int, nums)
        if x2 <= x1 or y2 <= y1:
            continue
        items.append({"label": label[:70], "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
                      "click": clickable, "edit": editable})
    items = [i for i in items if i["label"] or i["edit"]][:60]
    for idx, it in enumerate(items):
        it["i"] = idx
    return items


def describe(items):
    lines = []
    for it in items:
        flag = " [input]" if it["edit"] else (" [button]" if it["click"] else "")
        lines.append("%d: %s%s" % (it["i"], it["label"] or "(field)", flag))
    return "\n".join(lines) or "(no readable elements)"


def _act(action, items):
    kind = action.get("action")
    if kind == "tap":
        idx = action.get("index")
        target = next((i for i in items if i["i"] == idx), None)
        if not target:
            return "no element %s" % idx
        if any(w in target["label"].lower() for w in SENSITIVE):
            return "BLOCKED:" + target["label"]
        _rish("input tap %d %d" % (target["x"], target["y"]))
        return "tapped %s" % target["label"]
    if kind == "type":
        text = str(action.get("text", ""))[:200]
        # Arabic cannot go through `input text`; put it on the clipboard and paste.
        subprocess.run(["termux-clipboard-set", text], timeout=10)
        _rish("input keyevent 279")
        return "typed"
    if kind == "open":
        url = str(action.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(url)
        _rish("am start -a android.intent.action.VIEW -d '%s'" % url.replace("'", ""))
        time.sleep(3)
        return "opened"
    if kind == "back":
        _rish("input keyevent 4")
        return "back"
    if kind == "scroll":
        _rish("input swipe 500 1800 500 700 300" if action.get("direction") != "up" else "input swipe 500 700 500 1800 300")
        return "scrolled"
    return "unknown action"


TOOLS_BROWSER = [
    {"type": "function", "function": {"name": "tap", "description": "Tap a listed element by its index.",
        "parameters": {"type": "object", "properties": {"index": {"type": "integer"}}, "required": ["index"]}}},
    {"type": "function", "function": {"name": "type", "description": "Type text into the focused input field.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {"name": "open", "description": "Open a URL in Chrome, or search Google for the text if it is not a URL.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "scroll", "description": "Scroll the page.",
        "parameters": {"type": "object", "properties": {"direction": {"type": "string", "enum": ["up", "down"]}}, "required": ["direction"]}}},
    {"type": "function", "function": {"name": "back", "description": "Go back one screen.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "done", "description": "Finish with the answer for the user, in Arabic, with source links if any.",
        "parameters": {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}}},
]


def _llm(messages, base, key, model):
    local = base.startswith("http://127.0.0.1")
    body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 300,
            "tools": TOOLS_BROWSER, "tool_choice": "auto" if local else "required"}
    if local:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=240 if local else 90) as r:
        msg = (json.load(r).get("choices") or [{}])[0].get("message") or {}
    calls = msg.get("tool_calls") or []
    if not calls:
        return None
    fn = calls[0].get("function") or {}
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        args = {}
    return {"action": fn.get("name"), **args}


def run(goal, base, key, model):
    """Run the loop for one goal. Returns the final answer text."""
    history = [{"role": "system", "content": "You control an Android phone with Chrome to achieve the user's goal. "
                "Each turn you see the visible elements. Take ONE action per turn. Use open with a search query or URL to start. "
                "Never pay, buy, send, log in, delete or install. When you have the answer, call done with it in Arabic."},
               {"role": "user", "content": "Goal: " + goal}]
    notes = []
    for step in range(MAX_STEPS):
        items = read_screen()
        left = MAX_STEPS - step - 1
        hint = ("Answer NOW: call done with the answer from the visible text, with source links." if left <= 1 or step >= 3 else
                "If the visible text already answers the goal, call done now with the answer and sources; otherwise take one step.")
        history.append({"role": "user", "content": "Step %d of %d. %s\nVisible elements:\n%s" % (step + 1, MAX_STEPS, hint, describe(items))})
        action = _llm(history[-12:], base, key, model)
        if not action:
            notes.append("no action")
            break
        if action["action"] == "done":
            return str(action.get("answer", "")).strip() or "تم."
        result = _act(action, items)
        _trace("step %d: %s -> %s | elements=%d" % (step + 1, json.dumps(action, ensure_ascii=False)[:160], result[:80], len(items)))
        if result.startswith("BLOCKED:"):
            return "وقفت قبل خطوة حساسة (%s). محتاج موافقتك قبل ما أكمل." % result[8:]
        history.append({"role": "assistant", "content": json.dumps(action, ensure_ascii=False)})
        history.append({"role": "user", "content": "Result: " + result})
    return "ما قدرتش أكمل المهمة في الحد المسموح من الخطوات. آخر حالة: " + "; ".join(notes or ["لا توجد نتيجة"])
