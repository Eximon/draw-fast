"""One config store for the whole program.

Studio's page and the Telegram bot used to read and write data/config.json separately, so a
settings save during a chat could be lost. Both now go through this module and its lock.
"""

import json
import os
import threading

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME_DIR = os.environ.get("PROAI_HOME") or os.path.dirname(PROJECT_DIR)
DATA_DIR = os.environ.get("PROAI_DATA_DIR") or os.path.join(PROJECT_DIR, "data")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
CHATS_FILE = os.path.join(DATA_DIR, "chats.json")
LEGACY_TG_SETTINGS = os.path.join(HOME_DIR, "telegram-openai", "settings.json")

os.makedirs(DATA_DIR, exist_ok=True)

DEFAULT_CONFIG = {
    "provider": "local",
    "execution_mode": "review",
    "cloud_provider": "gemini",
    "gemini_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "openai_key": "",
    "openai_model": "gpt-4o-mini",
    "openrouter_key": "",
    "openrouter_model": "deepseek/deepseek-chat-v3-0324:free",
    "custom_base_url": "",
    "custom_key": "",
    "custom_model": "",
    "custom_system_prompt": "",
    "ctx_size": 4096,
    "threads": 6,
    "gpu_layers": 0,
    # The one place that describes the whole system: this app, n8n and OpenClaw.
    "system": {
        "studio": {"url": "http://127.0.0.1:8090"},
        "n8n": {
            "url": "http://127.0.0.1:5678",
            "enabled": True,
            "timeout_sec": 120,
            # n8n is not kept resident: Studio brings it up for a call and lets it go idle.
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
    },
}

DATA_LOCK = threading.RLock()


def _read_saved():
    cfg = {}
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    return cfg


def load_config():
    """Fresh read of the one config file, with the legacy Telegram key folded in."""
    with DATA_LOCK:
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(_read_saved())
        if os.path.isfile(LEGACY_TG_SETTINGS):
            try:
                with open(LEGACY_TG_SETTINGS, "r", encoding="utf-8") as f:
                    leg = json.load(f)
                if not cfg.get("gemini_key") and leg.get("gemini"):
                    cfg["gemini_key"] = leg["gemini"]
            except Exception:
                pass
        return cfg


def save_config(updates):
    """Merge the given fields into the saved file and return the merged config.

    Only known fields are written, and the write is atomic, so a save from the page and a save
    from the bot never drop each other's fields.
    """
    with DATA_LOCK:
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(_read_saved())
        for k, v in (updates or {}).items():
            if k == "system" and isinstance(v, dict):
                cfg["system"] = _merge_system(cfg.get("system"), v)
            elif k in DEFAULT_CONFIG:
                cfg[k] = v
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
        return cfg


def _merge_system(current, incoming):
    """Merge a partial system block so a save from one caller never drops another's fields."""
    merged = dict(DEFAULT_CONFIG["system"])
    if isinstance(current, dict):
        for part in ("studio", "n8n", "openclaw"):
            if isinstance(current.get(part), dict):
                merged[part] = dict(merged[part], **current[part])
        if isinstance(current.get("api_token"), str):
            merged["api_token"] = current["api_token"]
    for part in ("studio", "n8n", "openclaw"):
        if isinstance(incoming.get(part), dict):
            merged[part] = dict(merged.get(part) or {}, **incoming[part])
    if isinstance(incoming.get("api_token"), str):
        merged["api_token"] = incoming["api_token"]
    return merged


def masked_config(cfg):
    """What the API may return: no key values, only whether one is set."""
    fields = ("provider", "cloud_provider", "gemini_model", "openai_model", "openrouter_model",
              "custom_system_prompt", "ctx_size", "threads", "gpu_layers")
    out = {k: cfg[k] for k in fields if k in cfg}
    system_block = cfg.get("system") if isinstance(cfg.get("system"), dict) else {}
    out["system"] = {k: v for k, v in system_block.items() if k != "api_token"}
    out["system"]["api_token_set"] = bool(system_block.get("api_token"))
    for k in ("gemini_key", "openai_key", "openrouter_key"):
        out[f"{k}_set"] = bool(cfg.get(k))
    return out


def load_chats():
    with DATA_LOCK:
        if not os.path.isfile(CHATS_FILE):
            return []
        try:
            with open(CHATS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []


def save_chats(chats):
    with DATA_LOCK:
        tmp = CHATS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(chats, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CHATS_FILE)
