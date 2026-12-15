"""Multi-exit proxy pool with LRU scheduling and per-exit cooldowns."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable
from urllib.parse import urlsplit


@dataclass
class ProxyExit:
    url: str
    label: str
    last_used_at: float = 0.0
    syndication_cooldown_until: float = 0.0
    general_cooldown_until: float = 0.0
    consecutive_failures: int = 0
    success_count: int = 0
    failure_count: int = 0


def _sanitize_label(proxy_url: str) -> str:
    if not proxy_url:
        return "direct"
    parts = urlsplit(proxy_url)
    host = parts.hostname or "proxy"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


def _validate_proxy_url(proxy_url: str) -> str:
    value = str(proxy_url or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or not parts.port:
        raise ValueError(f"Unsupported proxy URL (expected http(s)://host:port): {_sanitize_label(value)}")
    return value


class ProxyPool:
    """Rotates across mihomo proxy ports while respecting per-IP rate limits."""

    def __init__(
        self,
        proxies: list[str] | tuple[str, ...] = (),
        *,
        monotonic: Callable[[], float] = time.monotonic,
        syndication_spacing_seconds: float = 15.0,
        rate_limit_cooldown_seconds: float = 180.0,
        error_cooldown_seconds: float = 30.0,
    ) -> None:
        self._monotonic = monotonic
        self.syndication_spacing = max(0.0, float(syndication_spacing_seconds))
        self.rate_limit_cooldown = max(1.0, float(rate_limit_cooldown_seconds))
        self.error_cooldown = max(1.0, float(error_cooldown_seconds))
        cleaned = [_validate_proxy_url(item) for item in proxies if str(item or "").strip()]
        if not cleaned:
            self._exits = [ProxyExit(url="", label="direct")]
        else:
            unique = list(dict.fromkeys(cleaned))
            self._exits = [ProxyExit(url=item, label=_sanitize_label(item)) for item in unique]

    @property
    def size(self) -> int:
        return len(self._exits)

    def pick(self, *, purpose: str = "general", exclude: set[str] | None = None) -> ProxyExit | None:
        """Pick the least-recently-used ready exit for the requested purpose."""
        now = self._monotonic()
        excluded = exclude or set()
        candidates = []
        for item in self._exits:
            if item.url in excluded:
                continue
            cooldown = (
                item.syndication_cooldown_until
                if purpose == "syndication"
                else item.general_cooldown_until
            )
            if cooldown <= now:
                candidates.append(item)
        if not candidates:
            return None
        chosen = min(candidates, key=lambda item: (item.consecutive_failures, item.last_used_at))
        chosen.last_used_at = now
        if purpose == "syndication" and self.syndication_spacing > 0:
            # Soft per-exit spacing prevents triggering per-IP 429 on syndication.
            chosen.syndication_cooldown_until = max(
                chosen.syndication_cooldown_until, now + self.syndication_spacing
            )
        return chosen

    def mark_success(self, exit_node: ProxyExit) -> None:
        exit_node.consecutive_failures = 0
        exit_node.success_count += 1

    def mark_rate_limited(self, exit_node: ProxyExit, *, purpose: str = "syndication") -> None:
        now = self._monotonic()
        exit_node.failure_count += 1
        exit_node.consecutive_failures += 1
        until = now + self.rate_limit_cooldown
        if purpose == "syndication":
            exit_node.syndication_cooldown_until = max(exit_node.syndication_cooldown_until, until)
        else:
            exit_node.general_cooldown_until = max(exit_node.general_cooldown_until, until)

    def mark_error(self, exit_node: ProxyExit, *, purpose: str = "general") -> None:
        now = self._monotonic()
        exit_node.failure_count += 1
        exit_node.consecutive_failures += 1
        backoff = min(self.rate_limit_cooldown, self.error_cooldown * (2 ** min(exit_node.consecutive_failures - 1, 3)))
        until = now + backoff
        if purpose == "syndication":
            exit_node.syndication_cooldown_until = max(exit_node.syndication_cooldown_until, until)
        else:
            exit_node.general_cooldown_until = max(exit_node.general_cooldown_until, until)

    def ready_count(self, *, purpose: str = "syndication") -> int:
        now = self._monotonic()
        return sum(
            1
            for item in self._exits
            if (item.syndication_cooldown_until if purpose == "syndication" else item.general_cooldown_until) <= now
        )

    def is_degraded(self) -> bool:
        return self.ready_count(purpose="syndication") == 0 or (
            self.size >= 2 and self.ready_count(purpose="syndication") * 2 < self.size
        )

    def stats(self) -> dict:
        now = self._monotonic()
        return {
            "total": self.size,
            "syndication_ready": self.ready_count(purpose="syndication"),
            "general_ready": self.ready_count(purpose="general"),
            "exits": [
                {
                    "label": item.label,
                    "syndication_cooldown_left": max(0, int(item.syndication_cooldown_until - now)),
                    "general_cooldown_left": max(0, int(item.general_cooldown_until - now)),
                    "success": item.success_count,
                    "failure": item.failure_count,
                }
                for item in self._exits
            ],
        }
