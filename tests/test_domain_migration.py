"""Tests for the yyslss.online domain migration and packaged defaults."""
from __future__ import annotations

import json
from pathlib import Path

from wechatrebot_manager.domain_migration import migrate_service_domains
from wechatrebot_manager.lifecycle import LifecycleController
from wechatrebot_manager.provider import (
    DEFAULT_PROVIDER_API_BASE,
    DEFAULT_PROVIDER_MODEL,
    provider_source_id,
    supports_thinking_toggle,
)


ROOT = Path(__file__).resolve().parents[1]


def test_packaged_defaults_use_yyslss_online_and_keep_github_updates() -> None:
    license_cfg = json.loads(
        (ROOT / "src/wechatrebot_manager/licensing-channel.json").read_text(encoding="utf-8")
    )
    assert license_cfg["service_url"] == "https://ss.yyslss.online/wechatrebot-license"

    update_cfg = json.loads(
        (ROOT / "src/wechatrebot_manager/update-channel.json").read_text(encoding="utf-8")
    )
    assert update_cfg["manifest_url"].startswith("https://github.com/")

    drama_cfg = json.loads(
        (ROOT / "vendor/data/config/jiang_short_drama_config.json").read_text(encoding="utf-8")
    )
    assert drama_cfg["player_url_template"] == (
        "https://player.yyslss.online/short-drama/player?url={url}&title={title}&episode={episode}"
    )
    assert drama_cfg["stateless_player_url"] == "https://player.yyslss.online/short-drama/player"
    assert drama_cfg["selection_store_api_url"] == "https://player.yyslss.online/short-drama/api/selections"

    assert DEFAULT_PROVIDER_API_BASE == "https://api.yyslss.online/v1"
    assert provider_source_id(DEFAULT_PROVIDER_API_BASE, DEFAULT_PROVIDER_MODEL) == "jyjapi"
    assert supports_thinking_toggle("https://api.yyslss.online/v1", "grok-4.6") is True
    assert supports_thinking_toggle("https://sub.xiuxianjyj.xin/v1", "grok-4.6") is True


def test_migrate_service_domains_rewrites_retired_official_hosts_only(tmp_path: Path) -> None:
    drama_path = tmp_path / "app/astrbot/data/config/jiang_short_drama_config.json"
    drama_path.parent.mkdir(parents=True)
    drama_path.write_text(
        json.dumps(
            {
                "player_url_template": "https://player.xiuxianjyj.xin/short-drama/player?url={url}&title={title}&episode={episode}",
                "stateless_player_url": "https://player.xiuxianjyj.xin/short-drama/player",
                "selection_store_api_url": "https://player.xiuxianjyj.xin/short-drama/api/selections",
                "selection_store_api_token": "keep-token",
            }
        ),
        encoding="utf-8",
    )

    cmd_path = tmp_path / "app/astrbot/data/cmd_config.json"
    cmd_path.write_text(
        json.dumps(
            {
                "provider_sources": [
                    {
                        "id": "jyjapi",
                        "api_base": "https://api.xiuxianjyj.xin/v1",
                        "embedding_api_base": "https://api.xiuxianjyj.xin/v1",
                        "key": ["secret-1"],
                    },
                    {
                        "id": "custom_sub",
                        "api_base": "https://sub.xiuxianjyj.xin/v1",
                        "embedding_api_base": "https://sub.xiuxianjyj.xin/v1",
                        "key": ["secret-2"],
                    },
                    {
                        "id": "deepseek",
                        "api_base": "https://api.deepseek.com/v1",
                        "key": ["secret-3"],
                    },
                ],
                "provider": [
                    {"id": "jyjapi/grok-4.6", "provider_source_id": "jyjapi"},
                    {"id": "legacy/direct", "api_base": "https://api.xiuxianjyj.xin/v1"},
                ],
            }
        ),
        encoding="utf-8",
    )

    assert migrate_service_domains(tmp_path) is True
    # Second run is a no-op.
    assert migrate_service_domains(tmp_path) is False

    migrated_drama = json.loads(drama_path.read_text(encoding="utf-8"))
    assert migrated_drama["player_url_template"] == (
        "https://player.yyslss.online/short-drama/player?url={url}&title={title}&episode={episode}"
    )
    assert migrated_drama["stateless_player_url"] == "https://player.yyslss.online/short-drama/player"
    assert migrated_drama["selection_store_api_url"] == "https://player.yyslss.online/short-drama/api/selections"
    assert migrated_drama["selection_store_api_token"] == "keep-token"

    migrated_cmd = json.loads(cmd_path.read_text(encoding="utf-8"))
    assert migrated_cmd["provider_sources"][0]["api_base"] == "https://api.yyslss.online/v1"
    assert migrated_cmd["provider_sources"][0]["embedding_api_base"] == "https://api.yyslss.online/v1"
    # Non-default custom endpoints must never be silently rewritten.
    assert migrated_cmd["provider_sources"][1]["api_base"] == "https://sub.xiuxianjyj.xin/v1"
    assert migrated_cmd["provider_sources"][2]["api_base"] == "https://api.deepseek.com/v1"
    assert migrated_cmd["provider"][1]["api_base"] == "https://api.yyslss.online/v1"


def test_migrate_service_domains_preserves_custom_short_drama_url_and_runs_on_lifecycle_init(
    tmp_path: Path,
) -> None:
    drama_path = tmp_path / "app/astrbot/data/config/jiang_short_drama_config.json"
    drama_path.parent.mkdir(parents=True)
    drama_path.write_text(
        json.dumps(
            {
                "stateless_player_url": "https://custom.player.example/short-drama/player",
                "selection_store_api_url": "https://player.xiuxianjyj.xin/short-drama/api/selections",
            }
        ),
        encoding="utf-8",
    )

    LifecycleController(tmp_path)

    migrated = json.loads(drama_path.read_text(encoding="utf-8"))
    assert migrated["stateless_player_url"] == "https://custom.player.example/short-drama/player"
    assert migrated["selection_store_api_url"] == "https://player.yyslss.online/short-drama/api/selections"
