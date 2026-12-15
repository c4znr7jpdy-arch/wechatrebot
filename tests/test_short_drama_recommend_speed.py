"""Regression tests for short-drama recommendation latency and source resilience."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from types import ModuleType

import aiohttp
import pytest

from test_short_drama_network_safety import _load_patched_search


def _vod_item(
    title: str,
    *,
    vod_time: str,
    type_id: str | int = 46,
    type_name: str = "短剧",
    m3u8_url: str | None = None,
) -> dict[str, object]:
    url = m3u8_url or f"https://cdn.example/{title}.m3u8"
    return {
        "vod_name": title,
        "vod_time": vod_time,
        "type_id": type_id,
        "type_name": type_name,
        "vod_play_url": f"第1集${url}",
    }


class _JsonResponse:
    def __init__(self, payload: dict[str, object], status: int = 200) -> None:
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")
        self.content = self

    async def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    async def __aenter__(self) -> _JsonResponse:
        return self

    async def __aexit__(self, *_args: object) -> None:
        pass


class _BytesResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self._body = body
        self.content = self

    async def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    async def __aenter__(self) -> _BytesResponse:
        return self

    async def __aexit__(self, *_args: object) -> None:
        pass


class _AsyncResponseContext:
    def __init__(self, factory):
        self._factory = factory
        self._response = None

    async def __aenter__(self):
        self._response = await self._factory()
        return self._response

    async def __aexit__(self, *_args: object) -> None:
        pass


def test_recommendation_patch_assembles_cleanly_in_staging(patched_plugins) -> None:
    checkout = patched_plugins / "jiang_short_drama"
    package_name = "assembled_short_drama_recommend_speed"
    package = ModuleType(package_name)
    package.__path__ = [str(checkout)]
    sys.modules[package_name] = package
    spec = importlib.util.spec_from_file_location(
        f"{package_name}.search", checkout / "search.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    assert hasattr(module, "_primary_recommendation_type_ids")
    assert hasattr(module.ShortDramaSearcher, "_select_available_recommendations")
    assert len(module.DEFAULT_SOURCES) == 12


@pytest.mark.asyncio
async def test_dead_and_slow_sources_do_not_stall_and_enter_cooldown(
    tmp_path, monkeypatch
) -> None:
    module, _ = _load_patched_search(tmp_path)
    monkeypatch.setattr(module, "_RECOMMEND_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(module, "_public_connector", lambda: None)

    sources = (
        module.Source("超时源", "https://timeout.example/api.php/provide/vod/"),
        module.Source("坏源", "https://broken.example/api.php/provide/vod/"),
        module.Source("慢源", "https://slow.example/api.php/provide/vod/"),
        module.Source("快源A", "https://fasta.example/api.php/provide/vod/"),
        module.Source("快源B", "https://fastb.example/api.php/provide/vod/"),
    )
    searcher = module.ShortDramaSearcher(sources=sources, max_concurrent=2)
    requests_log: list[tuple[str, dict[str, object]]] = []
    slow_cancelled = False

    class FakeSession:
        def __init__(self, **options) -> None:
            assert options["trust_env"] is False

        async def __aenter__(self) -> FakeSession:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

        def get(self, url: str, *, params=None, allow_redirects: bool = False):
            assert allow_redirects is False
            if url.endswith(".m3u8"):
                return _BytesResponse(b"#EXTM3U\n#EXTINF:5.0,\nseg.ts\n")
            requests_log.append((url, dict(params or {})))

            async def resolve():
                nonlocal slow_cancelled
                if "timeout.example" in url:
                    raise asyncio.TimeoutError("connect timed out")
                if "broken.example" in url:
                    raise aiohttp.ClientConnectionError("refused")
                if "slow.example" in url:
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        slow_cancelled = True
                        raise
                if (params or {}).get("ac") == "list":
                    return _JsonResponse(
                        {"class": [{"type_id": 46, "type_name": "短剧"}]}
                    )
                prefix = "A" if "fasta.example" in url else "B"
                items = [
                    _vod_item(
                        f"快剧{prefix}{i}",
                        vod_time=f"2026-12-15 12:{i:02d}:00",
                        type_id=46,
                        type_name="短剧",
                        m3u8_url=f"https://cdn.example/{prefix}-{i}.m3u8",
                    )
                    for i in range(1, 9)
                ]
                return _JsonResponse({"list": items})

            return _AsyncResponseContext(resolve)

    monkeypatch.setattr(module.aiohttp, "ClientSession", FakeSession)

    started = time.monotonic()
    results = await searcher.recommend_results(12)
    elapsed = time.monotonic() - started

    assert len(results) == 12
    assert elapsed < 1.5
    assert slow_cancelled is True
    assert "https://timeout.example/api.php/provide/vod/" in searcher._source_cooldown_until
    assert "https://broken.example/api.php/provide/vod/" in searcher._source_cooldown_until
    assert "https://slow.example/api.php/provide/vod/" not in searcher._source_cooldown_until

    # Next call skips cooled-down dead sources completely.
    requests_log.clear()
    searcher._recommendation_cache.clear()
    results_second = await searcher.recommend_results(12)
    assert len(results_second) == 12
    requested_urls = {url for url, _ in requests_log}
    assert "https://timeout.example/api.php/provide/vod/" not in requested_urls
    assert "https://broken.example/api.php/provide/vod/" not in requested_urls

    # If every source is in cooldown, searcher falls back to trying all sources.
    far_future = time.monotonic() + 999.0
    for source in sources:
        searcher._source_cooldown_until[source.url] = far_future
    requests_log.clear()
    searcher._recommendation_cache.clear()
    results_fallback = await searcher.recommend_results(12)
    assert len(results_fallback) == 12
    assert "https://fasta.example/api.php/provide/vod/" in {
        url for url, _ in requests_log
    }


@pytest.mark.asyncio
async def test_category_filtering_uses_cached_list_container_fallback_and_excludes_niches(
    tmp_path, monkeypatch
) -> None:
    module, _ = _load_patched_search(tmp_path)
    monkeypatch.setattr(module, "_public_connector", lambda: None)

    # Umbrella category selection must never narrow to sub-genres or adult categories.
    movie_classes = [
        {"type_id": 1, "type_pid": 0, "type_name": "电影"},
        {"type_id": 8, "type_pid": 0, "type_name": "伦理片"},
        {"type_id": 10, "type_pid": None, "type_name": "恐怖片"},
        {"type_id": 6, "type_pid": 1, "type_name": "动作片"},
    ]
    assert module._primary_recommendation_type_ids(movie_classes, "电影") == ("1",)

    drama_classes = [
        {"type_id": 30, "type_pid": 0, "type_name": "短剧"},
        {"type_id": 47, "type_pid": 30, "type_name": "擦边短剧"},
        {"type_id": 48, "type_pid": 30, "type_name": "AI漫剧"},
        {"type_id": 32, "type_pid": 30, "type_name": "古装仙侠"},
    ]
    assert module._primary_recommendation_type_ids(drama_classes, "短剧") == (
        "30",
        "48",
    )

    direct_source = module.Source("直出源", "https://direct.example/api.php/provide/vod/")
    container_source = module.Source(
        "容器源", "https://container.example/api.php/provide/vod/"
    )
    searcher = module.ShortDramaSearcher(sources=(direct_source, container_source))
    calls: list[tuple[str, dict[str, object]]] = []

    class FakeSession:
        def __init__(self, **_options) -> None:
            pass

        async def __aenter__(self) -> FakeSession:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

        def get(self, url: str, *, params=None, allow_redirects: bool = False):
            assert allow_redirects is False
            if url.endswith(".m3u8"):
                return _BytesResponse(b"#EXTM3U\n#EXTINF:6.0,\nseg.ts\n")
            query = dict(params or {})
            calls.append((url, query))

            if "direct.example" in url:
                if query.get("ac") == "list":
                    return _JsonResponse(
                        {
                            "class": [
                                {"type_id": 50, "type_pid": 0, "type_name": "擦边短剧"},
                                {"type_id": 46, "type_pid": 0, "type_name": "爽文短剧"},
                            ]
                        }
                    )
                if query.get("t") == "46":
                    return _JsonResponse(
                        {
                            "list": [
                                _vod_item(
                                    f"直出短剧{i}",
                                    vod_time=f"2026-12-15 11:{i:02d}:00",
                                    type_id=46,
                                    type_name="爽文短剧",
                                    m3u8_url=f"https://cdn.example/d-{i}.m3u8",
                                )
                                for i in range(1, 5)
                            ]
                        }
                    )
                return _JsonResponse({"list": []})

            # Container source: t=30 returns empty; unfiltered detail omits `class`
            # and labels items by child category `古装仙侠` (type_id=32, type_pid=30).
            if query.get("ac") == "list":
                return _JsonResponse({"class": drama_classes})
            if query.get("t") == "30":
                return _JsonResponse({"list": []})
            return _JsonResponse(
                {
                    "list": [
                        _vod_item(
                            f"古装短剧{i}",
                            vod_time=f"2026-12-15 10:{i:02d}:00",
                            type_id=32,
                            type_name="古装仙侠",
                            m3u8_url=f"https://cdn.example/c-{i}.m3u8",
                        )
                        for i in range(1, 5)
                    ]
                }
            )

    monkeypatch.setattr(module.aiohttp, "ClientSession", FakeSession)

    first = await searcher.recommend_results(6)
    titles = [item.title for item in first]
    assert len(titles) == 6
    assert any(title.startswith("直出短剧") for title in titles)
    assert any(title.startswith("古装短剧") for title in titles)
    assert (direct_source.url, {"ac": "detail", "pg": 1, "t": "46"}) in calls
    assert (container_source.url, {"ac": "detail", "pg": 1, "t": "30"}) in calls
    assert (container_source.url, {"ac": "detail", "pg": 1}) in calls

    # Second call (with recommendation cache cleared) reuses cached classes and
    # resolved type mapping without re-querying ac=list or empty container t=30.
    calls.clear()
    searcher._recommendation_cache.clear()
    second = await searcher.recommend_results(6)
    assert len(second) == 6
    assert not any(query.get("ac") == "list" for _, query in calls)
    assert (direct_source.url, {"ac": "detail", "pg": 1, "t": "46"}) in calls
    assert (container_source.url, {"ac": "detail", "pg": 1}) in calls
    assert (container_source.url, {"ac": "detail", "pg": 1, "t": "30"}) not in calls


@pytest.mark.asyncio
async def test_hls_probing_early_stop_and_tail_grace_preserve_recency_order(
    tmp_path, monkeypatch
) -> None:
    module, _ = _load_patched_search(tmp_path)
    monkeypatch.setattr(module, "_RECOMMEND_HLS_TAIL_GRACE_SECONDS", 0.05)

    searcher = module.ShortDramaSearcher()
    candidates = [
        module.Recommendation(
            result=module.SearchResult(
                title=f"短剧{i:02d}",
                source="测试源",
                episodes=(
                    module.Episode("第1集", f"https://cdn.example/item-{i:02d}.m3u8"),
                ),
            ),
            updated_at=f"2026-12-15 12:{59 - i:02d}:00",
            sort_key=f"2026121512{59 - i:02d}00",
        )
        for i in range(16)
    ]

    # Case 1: top 12 confirm immediately while tail probes hang -> stops immediately.
    tail_cancelled = 0

    async def probe_prefix_fast(_session, _sem, url: str) -> bool:
        nonlocal tail_cancelled
        index = int(url.rsplit("item-", 1)[1].split(".")[0])
        if index < 12:
            return True
        try:
            await asyncio.sleep(30)
            return True
        except asyncio.CancelledError:
            tail_cancelled += 1
            raise

    monkeypatch.setattr(searcher, "_probe_hls_available", probe_prefix_fast)
    started = time.monotonic()
    chosen = await searcher._select_available_recommendations(
        None, asyncio.Semaphore(12), candidates, 12
    )
    assert time.monotonic() - started < 0.5
    assert [item.title for item in chosen] == [f"短剧{i:02d}" for i in range(12)]
    assert tail_cancelled == 4

    # Case 2: index 1 hangs while 0 and 2..13 succeed -> tail grace skips index 1
    # and preserves strict recency order [0, 2, 3, ..., 12].
    hung_cancelled = False

    async def probe_with_hung_early(_session, _sem, url: str) -> bool:
        nonlocal hung_cancelled
        index = int(url.rsplit("item-", 1)[1].split(".")[0])
        if index in {1, 14, 15}:
            try:
                await asyncio.sleep(30)
                return True
            except asyncio.CancelledError:
                if index == 1:
                    hung_cancelled = True
                raise
        return True

    monkeypatch.setattr(searcher, "_probe_hls_available", probe_with_hung_early)
    started = time.monotonic()
    chosen = await searcher._select_available_recommendations(
        None, asyncio.Semaphore(12), candidates, 12
    )
    assert time.monotonic() - started < 0.5
    assert hung_cancelled is True
    assert [item.title for item in chosen] == [
        "短剧00",
        *(f"短剧{i:02d}" for i in range(2, 13)),
    ]


@pytest.mark.asyncio
async def test_concurrent_recommend_results_deduplicate_and_survive_caller_cancel(
    tmp_path, monkeypatch
) -> None:
    module, _ = _load_patched_search(tmp_path)
    searcher = module.ShortDramaSearcher()
    load_started = asyncio.Event()
    release_load = asyncio.Event()
    load_calls = 0

    async def fake_load(wanted: int, *, media_type: str | None, cache_key: str):
        nonlocal load_calls
        load_calls += 1
        load_started.set()
        await release_load.wait()
        return tuple(
            module.SearchResult(
                title=f"并发短剧{i}",
                source="测试源",
                episodes=(
                    module.Episode("第1集", f"https://cdn.example/c{i}.m3u8"),
                ),
            )
            for i in range(wanted)
        )

    monkeypatch.setattr(searcher, "_load_recommendations", fake_load)

    first_caller = asyncio.create_task(searcher.recommend_results(12))
    await load_started.wait()
    second_caller = asyncio.create_task(searcher.recommend_results(5))
    third_caller = asyncio.create_task(searcher.recommend_results(12))
    await asyncio.sleep(0)

    # Cancel initiating caller while peers are awaiting the shared inflight task.
    first_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_caller

    release_load.set()
    second, third = await asyncio.gather(second_caller, third_caller)

    assert load_calls == 1
    assert len(second) == 5
    assert len(third) == 12
    assert [item.title for item in second] == [item.title for item in third[:5]]
    assert searcher._recommendation_inflight == {}
