"""Idempotent migration of retired official service hostnames in user configs."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .config_lock import CONFIG_FILE_LOCK
from .json_io import write_json_atomic
from .port_config import _load_object


_SHORT_DRAMA_CONFIG = Path("app/astrbot/data/config/jiang_short_drama_config.json")
_ASTRBOT_CONFIG = Path("app/astrbot/data/cmd_config.json")

_OLD_PLAYER_HOST = "player.xiuxianjyj.xin"
_NEW_PLAYER_HOST = "player.yyslss.online"
_OLD_API_HOST = "api.xiuxianjyj.xin"
_NEW_API_HOST = "api.yyslss.online"

_SHORT_DRAMA_URL_FIELDS = (
    "player_url_template",
    "stateless_player_url",
    "selection_store_api_url",
)
_PROVIDER_URL_FIELDS = (
    "api_base",
    "embedding_api_base",
    "base_url",
)


def _replace_host(
    value: object,
    *,
    old_host: str,
    new_host: str,
    schemes: frozenset[str],
    path_prefix: str = "",
) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if (
        parsed.scheme.casefold() not in schemes
        or (parsed.hostname or "").casefold() != old_host
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    if path_prefix and not parsed.path.startswith(path_prefix):
        return None
    port_suffix = f":{parsed.port}" if parsed.port is not None else ""
    rewritten = urlunsplit(
        (parsed.scheme, f"{new_host}{port_suffix}", parsed.path, parsed.query, parsed.fragment)
    )
    return rewritten if rewritten != value else None


def _migrate_short_drama_config(root: Path) -> bool:
    path = root / _SHORT_DRAMA_CONFIG
    if not path.is_file():
        return False
    try:
        payload = _load_object(path)
    except (OSError, ValueError):
        return False
    if not payload:
        return False
    changed = False
    for field in _SHORT_DRAMA_URL_FIELDS:
        rewritten = _replace_host(
            payload.get(field),
            old_host=_OLD_PLAYER_HOST,
            new_host=_NEW_PLAYER_HOST,
            schemes=frozenset({"https"}),
            path_prefix="/short-drama/",
        )
        if rewritten is not None:
            payload[field] = rewritten
            changed = True
    if changed:
        write_json_atomic(path, payload)
    return changed


def _migrate_provider_api_bases(root: Path) -> bool:
    path = root / _ASTRBOT_CONFIG
    if not path.is_file():
        return False
    try:
        payload = _load_object(path)
    except (OSError, ValueError):
        return False
    if not payload:
        return False
    changed = False
    for section in ("provider_sources", "provider"):
        entries = payload.get(section)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for field in _PROVIDER_URL_FIELDS:
                rewritten = _replace_host(
                    entry.get(field),
                    old_host=_OLD_API_HOST,
                    new_host=_NEW_API_HOST,
                    schemes=frozenset({"http", "https"}),
                )
                if rewritten is not None:
                    entry[field] = rewritten
                    changed = True
    if changed:
        write_json_atomic(path, payload)
    return changed


def migrate_service_domains(install_root: str | Path) -> bool:
    """Rewrite retired official service hostnames while preserving custom URLs."""
    root = Path(install_root).expanduser().resolve()
    with CONFIG_FILE_LOCK:
        drama_changed = _migrate_short_drama_config(root)
        provider_changed = _migrate_provider_api_bases(root)
    return drama_changed or provider_changed


__all__ = ["migrate_service_domains"]
