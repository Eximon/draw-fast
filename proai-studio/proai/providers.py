import time
"""Provider calls and reply cleanup, shared by the page and the bot.

Both programs had their own copy of the thinking-off retry, the token floor, the timeouts and
the think-strip. This is the single copy. The streaming helpers write the same SSE shape the
page already reads, and the non-streaming helpers return the same plain text the bot already
sends.
"""

import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from . import config, engine, logs

MAX_OUT_TOKENS = 3072
EMPTY_NOTICE = "(الموديل رجّع رد فاضي. جرّب تاني أو غيّر الموديل.)"

# The page's trigger list and the bot's trigger list were different. Each keeps its own so
# neither side starts searching the web on prompts it used to answer offline.
STUDIO_SEARCH_TRIGGERS = [
    "خبر", "اخر", "آخر", "جديد", "مستجد", "موقع", "رابط", "نقابة", "قانون", "مرجع", "مصدر", 
    "اليوم", "دلوقتي", "حالي", "سعر", "اسعار", "أسعار", "أخبار", "اخبار",
    "الطقس", "مباراة", "نتيجة", "ابحث", "بحث", "جوجل", "النت", "تاريخ",
    "latest", "today", "current", "news", "price", "weather", "search",
    "2025", "2026", "score", "who won", "release date", "update",
]
BOT_SEARCH_TRIGGERS = [
    "خبر", "اخر", "آخر", "جديد", "مستجد", "موقع", "رابط", "نقابة", "قانون", "مرجع", "مصدر", 
    "اليوم", "دلوقتي", "سعر", "أسعار", "أخبار", "اخبار", "الطقس", "ابحث", "بحث",
    "جوجل", "today", "latest", "news", "price", "weather", "search", "2026",
]


def should_auto_search(query, triggers=None):
    q = (query or "").lower()
    return any(t in q for t in (triggers or STUDIO_SEARCH_TRIGGERS))


def clean_ddg_url(href):
    if "uddg=" in href:
        try:
            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            if "uddg" in parsed and parsed["uddg"]:
                return parsed["uddg"][0]
        except Exception:
            pass
    if href.startswith("//"):
        return "https:" + href
    return href


_SEARCH_CACHE = {}


def _searx_search(query, max_results=5):
    """Local SearXNG (JSON). Started on demand, stops by itself after 5 minutes. Returns [] if unavailable."""
    import subprocess, socket
    home = os.path.expanduser("~")
    def up():
        try:
            socket.create_connection(("127.0.0.1", 8091), timeout=0.5).close()
            return True
        except OSError:
            return False
    if not up():
        env = dict(os.environ, SEARXNG_SETTINGS_PATH=os.path.join(home, "searx-settings.yml"))
        try:
            subprocess.Popen(["timeout", "300", os.path.join(home, "searx-venv/bin/python"), "-m", "searx.webapp"],
                             cwd=os.path.join(home, "searxng"), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return []
        for _ in range(30):
            time.sleep(1)
            if up():
                break
        else:
            return []
    try:
        url = "http://127.0.0.1:8091/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
        data = json.load(urllib.request.urlopen(url, timeout=25))
    except Exception:
        return []
    out = []
    for r in data.get("results", []):
        href = r.get("url") or ""
        if not href.startswith(("http://", "https://")):
            continue
        out.append({"title": r.get("title", "").strip(), "snippet": (r.get("content") or "").strip(), "url": href})
        if len(out) >= max_results:
            break
    return out


def _bing_search(query, max_results=5):
    """Backup source when DuckDuckGo blocks or returns nothing."""
    url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "mkt": "en-US"})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return []
    out = []
    for block in re.findall(r'<li class="b_algo".*?</li>', raw, re.S)[:max_results]:
        m = re.search(r'<a[^>]*?href="(https?://[^"]+)"[^>]*>\s*<h2[^>]*>(.*?)</h2>', block, re.S)
        if not m:
            continue
        sn = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        out.append({"title": html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip(),
                    "snippet": html.unescape(re.sub(r"<[^>]+>", "", sn.group(1))).strip() if sn else "",
                    "url": m.group(1)})
    return out


def web_search(query, max_results=5, region=None):
    """DuckDuckGo HTML search with clean source URLs. Returns (results, error)."""
    key = (query, region)
    hit = _SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < 120:
        return hit[1], None
    params = {"q": query}
    if region:
        params["kl"] = region
    encoded = urllib.parse.urlencode(params)
    url = "https://html.duckduckgo.com/html/?%s" % encoded
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"
        },
    )
    results = []
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        titles = re.findall(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', raw, re.S)
        snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>', raw, re.S)
        for i, (href, t_html) in enumerate(titles[:max_results]):
            title = html.unescape(re.sub(r"<[^>]+>", "", t_html)).strip()
            snip = ""
            if i < len(snippets):
                snip = html.unescape(re.sub(r"<[^>]+>", "", snippets[i])).strip()
            results.append({"title": title, "snippet": snip, "url": clean_ddg_url(href)})
    except Exception as e:
        return [], str(e)
    if not results:
        results = _searx_search(query, max_results)
    if not results:
        results = _bing_search(query, max_results)
    if results:
        _SEARCH_CACHE[key] = (time.time(), results)
    return results, None


def convert_messages_for_openai(messages):
    """Ensure image attachments are formatted as OpenAI multimodal content."""
    out = []
    for m in messages:
        imgs = m.get("images") or []
        if imgs and m.get("role") == "user":
            parts = [{"type": "text", "text": m.get("content", "")}]
            for img in imgs:
                parts.append({"type": "image_url", "image_url": {"url": img}})
            out.append({"role": "user", "content": parts})
        else:
            out.append({"role": m.get("role", "user"), "content": m.get("content", "")})
    return out


def strip_think_prefix(text):
    """Drop leading empty think blocks, and a bare leading think tag, so a reply never opens
    with think markup. A block that holds real content is left alone."""
    t = (text or "").lstrip()
    open_tag = "<" + "think" + ">"
    close_tag = "<" + "/" + "think" + ">"
    while t.startswith(open_tag):
        end = t.find(close_tag)
        if end == -1:
            t = t[len(open_tag):].lstrip()
            continue
        if t[len(open_tag):end].strip():
            break
        t = t[end + len(close_tag):].lstrip()
    return t


def visible_from_message(msg):
    """Assistant text for any provider, falling back to reasoning_content so a thinking model
    never shows a blank reply."""
    if not isinstance(msg, dict):
        return ""
    text = strip_think_prefix((msg.get("content") or "").strip())
    if text:
        return text
    return strip_think_prefix((msg.get("reasoning_content") or "").strip())


def visible_answer(res):
    """Same rule, for a full completion response (the bot's shape)."""
    try:
        msg = res["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return ""
    return visible_from_message(msg)


class ThinkGate(object):
    """Hold back a leading empty think block while streaming so a reply never opens with it."""

    OPEN_TAG = "<" + "think" + ">"
    CLOSE_TAG = "<" + "/" + "think" + ">"

    def __init__(self):
        self.pending = ""
        self.opened = False

    def _partial_tag(self, s):
        for tag in (self.OPEN_TAG, self.CLOSE_TAG):
            if len(s) < len(tag) and tag.startswith(s):
                return True
        return False

    def feed(self, chunk):
        if self.opened:
            return chunk
        self.pending += chunk
        s = strip_think_prefix(self.pending)
        if not s.strip() or self._partial_tag(s.strip()):
            if len(self.pending) > 4096:
                self.opened = True
                return s
            return ""
        self.opened = True
        return s

    def flush(self):
        if self.opened:
            return ""
        self.opened = True
        return strip_think_prefix(self.pending)


def _headers_with(headers):
    hdrs = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36"}
    if headers:
        hdrs.update(headers)
    return hdrs


def _post_json_retry(url, payloads, headers=None, timeout=300):
    """POST JSON, trying each payload in turn and moving on when one gets HTTP 400."""
    hdrs = _headers_with(headers)
    for idx, payload in enumerate(payloads):
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 400 and idx < len(payloads) - 1:
                continue
            raise
    raise ValueError("no payload accepted")


def _open_stream_retry(url, payloads, headers=None, timeout=300):
    """Same as _post_json_retry but returns the open streaming response."""
    hdrs = _headers_with(headers)
    for idx, payload in enumerate(payloads):
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 400 and idx < len(payloads) - 1:
                continue
            raise
    raise ValueError("no payload accepted")


def post_json(url, payload, headers=None, timeout=120):
    """Plain POST returning JSON (the bot's cloud calls)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers_with(headers),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def local_chat(msgs, temperature=0.6, max_tokens=MAX_OUT_TOKENS):
    """Local llama-server call. Asks the chat template to skip thinking, and retries without
    that hint if the server rejects the field."""
    body = {"messages": msgs, "temperature": temperature, "max_tokens": max_tokens}
    try:
        return post_json("%s/v1/chat/completions" % engine.LLAMA_URL,
                         dict(body, chat_template_kwargs={"enable_thinking": False}), timeout=300)
    except urllib.error.HTTPError as e:
        if e.code == 400:
            return post_json("%s/v1/chat/completions" % engine.LLAMA_URL, body, timeout=300)
        raise


def call_provider_sync(provider, cfg, messages, temperature=0.6, max_tokens=MAX_OUT_TOKENS):
    """Non-streaming single call for Team Mode so models can see each other's replies."""
    if provider == "local":
        body = {"messages": convert_messages_for_openai(messages), "temperature": temperature,
                "max_tokens": max_tokens, "stream": False}
        asked = dict(body)
        asked["chat_template_kwargs"] = {"enable_thinking": False}
        res = _post_json_retry("%s/v1/chat/completions" % engine.LLAMA_URL, [asked, body], timeout=300)
        return visible_from_message(res["choices"][0]["message"])
    if provider == "gemini":
        key = cfg.get("gemini_key", "")
        model = cfg.get("gemini_model") or "gemini-3.5-flash-lite"
        sys_parts = []
        contents = []
        for m in messages:
            r_role = m.get("role", "user")
            txt = m.get("content", "")
            if r_role == "system":
                if txt:
                    sys_parts.append({"text": txt})
                continue
            g_role = "model" if r_role == "assistant" else "user"
            if txt:
                contents.append({"role": g_role, "parts": [{"text": txt}]})
            for med in (m.get("images") or []) + (m.get("media") or []):
                if isinstance(med, str) and med.startswith("data:") and ";base64," in med:
                    hdr, b64 = med.split(";base64,", 1)
                    mime = hdr[5:] or "application/octet-stream"
                    if contents and contents[-1]["role"] == g_role:
                        contents[-1]["parts"].append({"inline_data": {"mime_type": mime, "data": b64}})
                    else:
                        contents.append({"role": g_role, "parts": [{"inline_data": {"mime_type": mime, "data": b64}}]})
        payload = {"contents": contents, "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}}
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
               % (urllib.parse.quote(model), urllib.parse.quote(key)))
        asked = json.loads(json.dumps(payload))
        asked["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
        res = _post_json_retry(url, [asked, payload], timeout=300)
        parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        answer = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not strip_think_prefix(answer):
            answer = "".join(p.get("text", "") for p in parts if p.get("thought"))
        return strip_think_prefix(answer)
    if provider == "openai":
        key = cfg.get("openai_key", "")
        model = cfg.get("openai_model") or "gpt-4o-mini"
        body = {"model": model, "messages": convert_messages_for_openai(messages), "temperature": temperature,
                "max_tokens": max_tokens, "stream": False}
        req = urllib.request.Request("https://api.openai.com/v1/chat/completions",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer %s" % key}, method="POST")
        with urllib.request.urlopen(req, timeout=300) as r:
            return visible_from_message(json.load(r)["choices"][0]["message"])
    if provider == "openrouter":
        key = cfg.get("openrouter_key", "")
        model = cfg.get("openrouter_model") or "deepseek/deepseek-chat-v3-0324:free"
        body = {"model": model, "messages": convert_messages_for_openai(messages), "temperature": temperature,
                "max_tokens": max_tokens, "stream": False}
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer %s" % key,
                                              "HTTP-Referer": "http://localhost:8090",
                                              "X-Title": "ProAI Team"}, method="POST")
        with urllib.request.urlopen(req, timeout=300) as r:
            return visible_from_message(json.load(r)["choices"][0]["message"])
    raise ValueError("Unsupported provider: %s" % provider)


def _write_sse(handler, obj):
    handler.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
    handler.wfile.flush()


def _sse_headers(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()


def stream_openai_compatible(handler, url, api_key, model_name, messages, temperature, max_tokens,
                             extra_headers=None, search_hits=None, search_note=""):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36",
    }
    if api_key:
        headers["Authorization"] = "Bearer %s" % api_key
    if extra_headers:
        headers.update(extra_headers)

    body = {
        "messages": convert_messages_for_openai(messages),
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if model_name:
        body["model"] = model_name

    if ":%d" % engine.LLAMA_PORT in url:
        asked = dict(body)
        asked["chat_template_kwargs"] = {"enable_thinking": False}
        resp = _open_stream_retry(url, [asked, body], headers=headers, timeout=300)
    else:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        resp = urllib.request.urlopen(req, timeout=300)

    with resp:
        _sse_headers(handler)
        if search_note or search_hits:
            _write_sse(handler, {"proai_meta": search_note, "sources": search_hits or []})

        gate = ThinkGate()
        reasoning_acc = []
        visible = []

        def emit(delta):
            _write_sse(handler, {"choices": [{"delta": delta}]})

        try:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    break
                try:
                    j = json.loads(data_str)
                except Exception:
                    continue
                try:
                    delta = j["choices"][0].get("delta") or {}
                except (KeyError, IndexError, TypeError):
                    continue
                rsn = delta.get("reasoning_content") or ""
                if rsn:
                    reasoning_acc.append(rsn)
                    emit({"reasoning_content": rsn})
                txt = delta.get("content") or ""
                if txt:
                    out = gate.feed(txt)
                    if out:
                        visible.append(out)
                        emit({"content": out})
            tail = gate.flush()
            if tail:
                visible.append(tail)
                emit({"content": tail})
            if not "".join(visible).strip():
                fallback = strip_think_prefix("".join(reasoning_acc).strip()) or EMPTY_NOTICE
                emit({"content": fallback})
            handler.wfile.write(b"data: [DONE]\n\n")
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def stream_groq_robust(handler, api_key, model_name, messages, temperature, max_tokens,
                        search_hits=None, search_note=""):
    """Buffer and retry once when a reasoning model spends its budget without visible text."""
    base_tokens = max(int(max_tokens or 0), 1024)
    last_reasoning = ""
    for attempt, budget in enumerate((base_tokens, min(max(base_tokens * 2, 2048), 8192))):
        body = {"model": model_name, "messages": convert_messages_for_openai(messages),
                "temperature": temperature, "max_tokens": budget, "stream": True}
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=_headers_with({"Authorization": "Bearer %s" % api_key}), method="POST")
        text_parts, reasoning_parts = [], []
        with urllib.request.urlopen(req, timeout=300) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data: ") or line[6:].strip() == "[DONE]":
                    continue
                try:
                    chunk = json.loads(line[6:].strip())
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                except Exception:
                    continue
                if delta.get("content"):
                    text_parts.append(delta["content"])
                if delta.get("reasoning") or delta.get("reasoning_content"):
                    reasoning_parts.append(delta.get("reasoning") or delta.get("reasoning_content"))
        visible = "".join(text_parts)
        last_reasoning = "".join(reasoning_parts)
        if visible.strip():
            break
        if attempt == 0:
            continue
    if not visible.strip():
        visible = strip_think_prefix(last_reasoning.strip()) or EMPTY_NOTICE
    _sse_headers(handler)
    if search_note or search_hits:
        _write_sse(handler, {"proai_meta": search_note, "sources": search_hits or []})
    _write_sse(handler, {"choices": [{"delta": {"content": visible}}]})
    handler.wfile.write(b"data: [DONE]\n\n")
    handler.wfile.flush()


def stream_gemini(handler, api_key, model_name, messages, temperature, max_tokens,
                  search_hits=None, search_note=""):
    """Stream from Google Gemini REST API and emit OpenAI-compatible SSE chunks."""
    sys_parts = []
    contents = []
    for m in messages:
        role = m.get("role", "user")
        text = m.get("content", "")
        if role == "system":
            if text:
                sys_parts.append({"text": text})
            continue
        g_role = "model" if role == "assistant" else "user"
        parts = []
        if text:
            parts.append({"text": text})
        for img in (m.get("images") or []) + (m.get("media") or []):
            if img.startswith("data:") and ";base64," in img:
                header, b64 = img.split(";base64,", 1)
                mime = header[5:] or "application/octet-stream"
                parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        if parts:
            contents.append({"role": g_role, "parts": parts})

    payload = {"contents": contents, "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}}
    if sys_parts:
        payload["systemInstruction"] = {"parts": sys_parts}

    url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:streamGenerateContent?alt=sse&key=%s"
           % (urllib.parse.quote(model_name), urllib.parse.quote(api_key)))
    asked = json.loads(json.dumps(payload))
    asked["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
    resp = _open_stream_retry(url, [asked, payload], timeout=300)

    with resp:
        _sse_headers(handler)
        if search_note or search_hits:
            _write_sse(handler, {"proai_meta": search_note, "sources": search_hits or []})

        gate = ThinkGate()
        reasoning_acc = []
        visible = []

        def emit(delta):
            _write_sse(handler, {"choices": [{"delta": delta}]})

        try:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    j = json.loads(data_str)
                except Exception:
                    continue
                for cand in j.get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        txt = part.get("text", "") or ""
                        if not txt:
                            continue
                        if part.get("thought"):
                            reasoning_acc.append(txt)
                            emit({"reasoning_content": txt})
                            continue
                        out = gate.feed(txt)
                        if out:
                            visible.append(out)
                            emit({"content": out})
            tail = gate.flush()
            if tail:
                visible.append(tail)
                emit({"content": tail})
            if not "".join(visible).strip():
                fallback = strip_think_prefix("".join(reasoning_acc).strip()) or EMPTY_NOTICE
                emit({"content": fallback})
            handler.wfile.write(b"data: [DONE]\n\n")
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def ask_text(prompt, provider=None, system_prompt=None, max_tokens=MAX_OUT_TOKENS, temperature=0.6):
    """One question, one answer, no history. This is the shape a local API caller needs."""
    cfg = config.load_config()
    provider = provider or cfg.get("provider") or "local"
    msgs = []
    if system_prompt:
        msgs.append({"role": "system", "content": system_prompt})
    msgs.append({"role": "user", "content": prompt})

    if provider == "local":
        if not engine.ENGINE.health():
            raise RuntimeError("المحرك المحلي متوقف — شغّل موديل من الصفحة أو بأمر /use")
        engine.ENGINE.begin_request()
        try:
            res = local_chat(msgs, temperature, max_tokens)
        finally:
            engine.ENGINE.end_request()
        return visible_answer(res) or EMPTY_NOTICE
    if provider == "gemini":
        key = cfg.get("gemini_key", "")
        if not key:
            raise RuntimeError("Gemini API key not configured in Settings")
        res = post_json(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            {"model": cfg.get("gemini_model") or "gemini-3.5-flash-lite",
             "messages": msgs, "temperature": temperature},
            {"Authorization": "Bearer %s" % key}, timeout=300)
        return visible_answer(res) or EMPTY_NOTICE
    if provider == "openai":
        key = cfg.get("openai_key", "")
        if not key:
            raise RuntimeError("OpenAI API key not configured in Settings")
        res = post_json(
            "https://api.openai.com/v1/chat/completions",
            {"model": cfg.get("openai_model") or "gpt-4o-mini", "messages": msgs, "temperature": temperature},
            {"Authorization": "Bearer %s" % key}, timeout=300)
        return visible_answer(res) or EMPTY_NOTICE
    if provider == "openrouter":
        key = cfg.get("openrouter_key", "")
        if not key:
            raise RuntimeError("OpenRouter API key not configured in Settings")
        res = post_json(
            "https://openrouter.ai/api/v1/chat/completions",
            {"model": cfg.get("openrouter_model") or "deepseek/deepseek-chat-v3-0324:free",
             "messages": msgs, "temperature": temperature},
            {"Authorization": "Bearer %s" % key, "HTTP-Referer": "http://localhost:8090",
             "X-Title": "ProAI Studio"}, timeout=300)
        return visible_answer(res) or EMPTY_NOTICE
    raise RuntimeError("Unsupported provider: %s" % provider)
