"""Shared core for every front-end (web page, app, Telegram bot).
One place decides: exact phone commands first, then the model chooses a phone tool
(cloud or on-device, same tools, same cost policy). Front-ends only show the result."""
from . import device_tools, engine, config


def route(messages, provider, payload=None, cfg=None):
    """Return the tool result text, or None when the answer should come from the normal chat."""
    payload = payload or {}
    cfg = cfg or config.load_config()
    last_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
    if not isinstance(last_user, str) or not last_user.strip():
        return None
    user_turns = [m.get("content", "") for m in messages if m.get("role") == "user" and isinstance(m.get("content", ""), str)]
    prev = user_turns[-2] if len(user_turns) >= 2 else ""
    device_tools._SEARCH_CTX[0] = (prev + " " + last_user).strip() if (prev and len(last_user.split()) <= 4) else last_user
    routed = device_tools.intent(last_user)
    if routed:
        return device_tools.execute(*routed)
    if provider in ("groq", "local", "gemini"):
        try:
            result = device_tools.select_any(messages, provider, cfg, payload, engine.LLAMA_URL)
        except Exception:
            if provider == "local":
                raise
            if not engine.ENGINE.health():
                return "وصلت للحد المجاني للسحابي، والموديل المحلي مش شغال. شغّله من الإعدادات وأكمل."
            result = device_tools.select_any(messages, "local", cfg, payload, engine.LLAMA_URL)
        if result is None and any(h in last_user.lower() for h in device_tools._GROUP_HINTS["search"]):
            return device_tools.execute("web_search", {"query": last_user.strip()[:240]})
        return result
    return None
