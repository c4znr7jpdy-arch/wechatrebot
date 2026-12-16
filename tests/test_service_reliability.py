from types import SimpleNamespace
import asyncio

import pytest

from services.twitter_relay.scheduler import RelayScheduler
from services.twitter_relay.upstream import UpstreamError
from services.activation_service.free_models import FreeModelGateway, ModelConfig
from wechatrebot_manager.licensing.protocol import LicenseError


def scheduler(fetch):
    pool = SimpleNamespace(ready_count=lambda **kwargs:2,is_degraded=lambda:False)
    return RelayScheduler(SimpleNamespace(proxy_pool=pool,fetch_timeline=fetch),None,monotonic=lambda:1000.0)


@pytest.mark.asyncio
async def test_backoff_admits_next_user_and_does_not_spin(monkeypatch):
    calls = []
    async def fetch(name):
        calls.append(name)
        if name != "third":
            raise UpstreamError("timeout","unavailable")
        return SimpleNamespace(tweets=[],latest_id="1",source="mock")
    relay = scheduler(fetch)
    relay._register_interest("owner", ["first","second","third"])
    rounds = []
    async def tick(coro, **kw):
        coro.close()
        rounds.append(1)
        if len(rounds)==4:
            relay._stop.set()
    monkeypatch.setattr("services.twitter_relay.scheduler.asyncio.wait_for",tick)
    await relay._background_loop()
    assert calls == ["first","second","third"]


@pytest.mark.asyncio
async def test_sync_only_commits_complete_subscription_sets():
    async def fetch(name):
        return SimpleNamespace(tweets=[],latest_id="1",source="mock")
    s = scheduler(fetch)
    async def sync(name,**options):
        await s.sync("owner",[{"username":name}],**options)
    await sync("a")
    await sync("b")
    await sync("c",lookup=True)
    await sync("y",cycle="next",part=1,parts=2)
    assert s._license_authors["owner"] == {"a","b"}
    await sync("x",cycle="next",part=0,parts=2)
    assert s._license_authors["owner"] == {"x","y"}


@pytest.mark.asyncio
async def test_cancel_last_waiter_then_refresh():
    gate = asyncio.Event()
    started = asyncio.Event()
    calls = []
    async def fetch(name):
        calls.append(name)
        started.set()
        await gate.wait()
        return SimpleNamespace(tweets=[],latest_id="1",source="fake")
    s = scheduler(fetch)
    task = asyncio.create_task(s.refresh_author("name"))
    await started.wait()
    task.cancel()
    await asyncio.gather(task,return_exceptions=True)
    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not s._inflight
    await s.refresh_author("name")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_failed_model_catalog_shared():
    calls = []
    class Catalog:
        def get(self,*args,**kwargs):
            calls.append(1)
            return self
        async def __aenter__(self):
            await asyncio.sleep(0)
            raise TimeoutError()
        async def __aexit__(self,*args):
            pass
    gateway = FreeModelGateway(None,None,None)
    gateway.session = Catalog()
    results = await asyncio.gather(*(gateway._models(ModelConfig('mock',None)) for _ in range(6)),
                                   return_exceptions=True)
    assert len(calls)==1
    assert all(isinstance(result,LicenseError) for result in results)
