"""Model Router for AgentCore: picks local or free cloud model by task and device state.

Quota-aware: a provider that answers 429 is benched until its cooldown ends.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Provider:
    name: str
    kind: str            # "local" or "cloud"
    max_complexity: int  # 1 (simple) .. 3 (complex) it handles well
    min_ram_mb: int = 0  # local models need free RAM
    benched_until: float = field(default=0.0)


DEFAULT_PROVIDERS = [
    Provider("llama-local-3b-q4", "local", 1, min_ram_mb=2500),
    Provider("gemini-free", "cloud", 3),
    Provider("openrouter-free", "cloud", 2),
    Provider("groq-free", "cloud", 2),
    Provider("cerebras-free", "cloud", 2),
]


class ModelRouter:
    def __init__(self, providers=None, cooldown_s: float = 900.0):
        self.providers = providers or [Provider(**vars(p)) for p in DEFAULT_PROVIDERS]
        self.cooldown_s = cooldown_s

    def pick(self, complexity: int, free_ram_mb: int | None, offline: bool = False, now: float | None = None) -> str | None:
        """Return the best available provider name, or None if nothing fits."""
        now = time.time() if now is None else now
        for p in self.providers:  # list order = preference order
            if p.benched_until > now or p.max_complexity < complexity:
                continue
            if p.kind == "local":
                if free_ram_mb is None or free_ram_mb < p.min_ram_mb:
                    continue
            elif offline:
                continue
            return p.name
        return None

    def report_quota_error(self, name: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for p in self.providers:
            if p.name == name:
                p.benched_until = now + self.cooldown_s
