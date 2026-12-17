"""Long-term memory summaries follow the current chat provider."""
from __future__ import annotations

import asyncio
from types import MethodType, SimpleNamespace as NS

from test_hot_config_runtime import _runtime_function
from test_livingmemory_patch import patched_plugin  # noqa: F401


class _Provider:
    def __init__(self, name: str, calls: list[str]):
        self.name = name
        self.calls = calls

    async def text_chat(self, *, prompt, system_prompt):
        self.calls.append(self.name)
        return NS(completion_text='{"summary":"ok","topics":[],"key_facts":[],"importance":0.5}')


def test_summary_uses_the_provider_selected_for_each_session(patched_plugin):
    source = (patched_plugin / "core/processors/memory_processor.py").read_text("utf-8")
    calls = []
    default = _Provider("default", calls)
    group = _Provider("group", calls)
    context = NS(get_using_provider=lambda umo=None: group if umo == "wechat:GroupMessage:room" else default)
    processor = NS(context=context, _llm_provider=None)
    scope = {"asyncio": asyncio, "random": __import__("random")}
    processor._get_current_llm_provider = MethodType(
        _runtime_function(source, "_get_current_llm_provider", scope), processor
    )
    processor._call_llm_with_retry = MethodType(
        _runtime_function(source, "_call_llm_with_retry", scope), processor
    )

    async def run():
        await processor._call_llm_with_retry("prompt", "system", umo="wechat:GroupMessage:room")
        await processor._call_llm_with_retry("prompt", "system", umo="wechat:FriendMessage:user")

    asyncio.run(run())
    assert calls == ["group", "default"]


def test_old_saved_llm_binding_is_removed_without_touching_embedding(patched_plugin):
    schema = (patched_plugin / "_conf_schema.json").read_text("utf-8")
    initializer = (patched_plugin / "core/plugin_initializer.py").read_text("utf-8")
    finalizer = (patched_plugin / "core/plugin_initializer_finalize.py").read_text("utf-8")
    assert '"llm_provider_id"' not in schema
    assert 'config_manager.get("provider_settings.llm_provider_id")' not in initializer
    assert 'config_manager.get("provider_settings.llm_provider_id")' not in finalizer
    assert '"embedding_provider_id"' in schema
