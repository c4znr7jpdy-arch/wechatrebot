"""In-memory active author registry, Singleflight cache, and background refresher."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
from dataclasses import dataclass, field
import time
from typing import Any, Callable

from .media import MediaStore
from .upstream import TwitterUpstream, UpstreamError, normalize_tweet_id, normalize_username

ACTIVE_LICENSE_TTL_SECONDS = 600.0
DEFAULT_REFRESH_INTERVAL_SECONDS = 120.0
DEFAULT_POLL_SECONDS = 180
DEGRADED_POLL_SECONDS = 360
SEVERE_POLL_SECONDS = 600
MAX_CACHED_AUTHORS = 500
MAX_TWEETS_PER_AUTHOR = 30
PROFILE_CACHE_TTL = 15 * 60
STATUS_CACHE_TTL = 12 * 3600
TWEET_CACHE_TTL = 24 * 3600
MAX_PROFILES = 1000
MAX_STATUSES = 2000


@dataclass
class AuthorState:
    username: str
    tweets: list[dict[str, Any]] = field(default_factory=list)
    latest_id: str = ""
    fetched_at: float = 0.0
    last_error: str = ""
    source: str = ""
    consecutive_failures: int = 0
    next_attempt: float = 0.0
    active_licenses: dict[str, float] = field(default_factory=dict)


class RelayScheduler:
    """Keeps active authors warm in memory; never persists tweet text to disk."""

    def __init__(
        self,
        upstream: TwitterUpstream,
        media: MediaStore,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        refresh_interval: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
        idle_ttl: float = ACTIVE_LICENSE_TTL_SECONDS,
        max_authors: int = MAX_CACHED_AUTHORS,
    ) -> None:
        self.upstream = upstream
        self.media = media
        self.clock = clock
        self.monotonic = monotonic
        self.refresh_interval = max(15.0, float(refresh_interval))
        self.idle_ttl = max(30.0, float(idle_ttl))
        self.max_authors = max(10, int(max_authors))
        self._authors: OrderedDict[str, AuthorState] = OrderedDict()
        self._license_authors: dict[str, set[str]] = {}
        self._inflight: dict[str, asyncio.Task] = {}
        self._cycles: dict[str, tuple[float, str, int, dict[int, list[str]]]] = {}
        self._profiles: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._statuses: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._stop = asyncio.Event()
        self._bg_task: asyncio.Task | None = None

    def start(self) -> None:
        if self._bg_task is None or self._bg_task.done():
            self._stop.clear()
            self._bg_task = asyncio.create_task(self._background_loop(), name="twitter-relay-scheduler")

    async def stop(self) -> None:
        self._stop.set()
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
            await asyncio.gather(self._bg_task, return_exceptions=True)
        for task in list(self._inflight.values()):
            task.cancel()
        if self._inflight:
            await asyncio.gather(*self._inflight.values(), return_exceptions=True)
        self._inflight.clear()

    def _rewrite_tweet_media(self, tweet: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(tweet)
        if result.get("avatar"):
            result["avatar"] = self.media.register(result["avatar"], "avatar")
        result["images"] = [
            url for url in (self.media.register(item, "image") for item in result.get("images") or []) if url
        ]
        result["videos"] = [
            url for url in (self.media.register(item, "video") for item in result.get("videos") or []) if url
        ]
        previews = []
        for preview in result.get("video_previews") or []:
            if isinstance(preview, dict) and preview.get("poster"):
                mapped = self.media.register(preview["poster"], "image")
                if mapped:
                    previews.append({"poster": mapped, "duration": str(preview.get("duration") or "")})
        result["video_previews"] = previews
        quote = result.get("quote")
        if isinstance(quote, dict):
            if quote.get("avatar"):
                quote["avatar"] = self.media.register(quote["avatar"], "avatar")
            quote["images"] = [
                url for url in (self.media.register(item, "image") for item in quote.get("images") or []) if url
            ]
            quote["videos"] = [
                url for url in (self.media.register(item, "video") for item in quote.get("videos") or []) if url
            ]
            q_previews = []
            for preview in quote.get("video_previews") or []:
                if isinstance(preview, dict) and preview.get("poster"):
                    mapped = self.media.register(preview["poster"], "image")
                    if mapped:
                        q_previews.append({"poster": mapped, "duration": str(preview.get("duration") or "")})
            quote["video_previews"] = q_previews
        return result

    def _prune_inactive(self) -> None:
        now = self.monotonic()
        self._cycles = {lid: state for lid, state in self._cycles.items() if state[0] > now}
        expired_authors: list[str] = []
        for key, state in self._authors.items():
            state.active_licenses = {
                lid: exp for lid, exp in state.active_licenses.items() if exp > now
            }
            if not state.active_licenses and (now - state.fetched_at > self.idle_ttl):
                expired_authors.append(key)
        for key in expired_authors:
            self._authors.pop(key, None)
        for lid in list(self._license_authors):
            remaining = {k for k in self._license_authors[lid] if k in self._authors and lid in self._authors[k].active_licenses}
            if remaining:
                self._license_authors[lid] = remaining
            else:
                self._license_authors.pop(lid, None)

    def _register_interest(self, license_id: str, usernames: list[str]) -> None:
        now = self.monotonic()
        expires = now + self.idle_ttl
        wanted = {u.casefold(): u for u in usernames}
        previous = self._license_authors.get(license_id, set())
        for removed in previous - set(wanted):
            author = self._authors.get(removed)
            if author is not None:
                author.active_licenses.pop(license_id, None)
        self._license_authors[license_id] = set(wanted)

        for key, display in wanted.items():
            author = self._authors.get(key)
            if author is None:
                while len(self._authors) >= self.max_authors:
                    evicted_key, evicted = next(iter(self._authors.items()))
                    if evicted.active_licenses and len(self._authors) == self.max_authors:
                        self._authors.popitem(last=False)
                    else:
                        self._authors.pop(evicted_key, None)
                author = AuthorState(username=display)
                self._authors[key] = author
            else:
                self._authors.move_to_end(key)
            author.active_licenses[license_id] = expires

    async def _singleflight(self, key: str, factory: Callable[[], Any]):
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(factory())
            self._inflight[key] = task

            def finished(done):
                if self._inflight.get(key) is done:
                    self._inflight.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def refresh_author(self, username: str) -> AuthorState:
        clean = normalize_username(username)
        key = clean.casefold()

        async def _do_fetch() -> AuthorState:
            author = self._authors.get(key)
            if author is None:
                author = AuthorState(username=clean)
                self._authors[key] = author
            try:
                result = await self.upstream.fetch_timeline(clean)
                author.tweets = result.tweets[-MAX_TWEETS_PER_AUTHOR:]
                if result.latest_id:
                    author.latest_id = (
                        result.latest_id
                        if not author.latest_id or int(result.latest_id) > int(author.latest_id)
                        else author.latest_id
                    )
                author.fetched_at = self.monotonic()
                author.last_error = ""
                author.source = result.source
                author.consecutive_failures = 0
                author.next_attempt = author.fetched_at + self.refresh_interval
            except UpstreamError as exc:
                author.last_error = exc.code
                author.consecutive_failures += 1
                delay = self.refresh_interval * 2 ** min(2, author.consecutive_failures)
                author.next_attempt = self.monotonic() + min(600.0, delay)
                if exc.code == "not_found":
                    author.fetched_at = self.monotonic()
            return author

        return await self._singleflight(f"timeline:{key}", _do_fetch)

    async def _background_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._prune_inactive()
                now = self.monotonic()
                due: list[AuthorState] = []
                for author in self._authors.values():
                    if not author.active_licenses:
                        continue
                    if now >= author.next_attempt:
                        due.append(author)
                due.sort(key=lambda a: a.next_attempt)
                # Refresh gently in small batches so syndication exits never burst into 429.
                ready_exits = max(1, self.upstream.proxy_pool.ready_count(purpose="syndication"))
                batch_limit = min(len(due), min(2, ready_exits))
                if batch_limit > 0:
                    await asyncio.gather(
                        *(self.refresh_author(author.username) for author in due[:batch_limit]),
                        return_exceptions=True,
                    )
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=10.0)
            except TimeoutError:
                pass

    def recommended_poll_seconds(self) -> int:
        if self.upstream.proxy_pool.ready_count(purpose="syndication") == 0:
            return SEVERE_POLL_SECONDS
        if self.upstream.proxy_pool.is_degraded():
            return DEGRADED_POLL_SECONDS
        active = [a for a in self._authors.values() if a.active_licenses]
        if active and sum(1 for a in active if a.consecutive_failures >= 2) * 2 > len(active):
            return DEGRADED_POLL_SECONDS
        return DEFAULT_POLL_SECONDS

    def _sync_interest(self, owner, names, cycle, part, parts, lookup, limit):
        """Only swap a complete snapshot. Older clients send incremental leases."""
        if lookup:
            return
        if cycle:
            previous = self._cycles.get(owner)
            if previous and previous[1] == cycle:
                if previous[2] != parts:
                    raise ValueError("订阅分批总数不一致。")
                pages = previous[3]
            else:
                pages = {}
            pages[part] = names
            combined = list(dict.fromkeys(n.casefold() for page in pages.values() for n in page))
            if len(combined) > limit:
                self._cycles.pop(owner, None)
                raise ValueError(f"订阅数量超过上限 {limit}。")
            self._cycles[owner] = (self.monotonic() + 120, cycle, parts, pages)
            if len(pages) == parts:
                self._register_interest(owner, [n for i in range(parts) for n in pages[i]])
                self._cycles.pop(owner, None)
            return
        # Legacy clients also use /sync for ad hoc timeline lookups. Expire missing
        # names naturally instead of replacing the registry on every partial request.
        old = self._license_authors.get(owner, set())
        if len(old | {n.casefold() for n in names}) > limit:
            raise ValueError(f"订阅数量超过上限 {limit}。")
        times = {n: self._authors[n].active_licenses.get(owner) for n in old if n in self._authors}
        self._register_interest(owner, [*times, *names])
        updated = {n.casefold() for n in names}
        for name, expires in times.items():
            if name not in updated and expires is not None and name in self._authors:
                self._authors[name].active_licenses[owner] = expires

    async def sync(
        self,
        license_id: str,
        items: list[dict[str, Any]],
        *,
        max_per_user: int = 5,
        cycle: str = "", part: int = 0, parts: int = 1, lookup: bool = False, limit: int = 50,
    ) -> dict[str, Any]:
        max_per_user = max(1, min(int(max_per_user), 20))
        deduped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in items:
            uname = normalize_username(row.get("username"))
            since = str(row.get("since_id") or "").strip()
            if since and not since.isdigit():
                since = ""
            key = uname.casefold()
            if key in seen:
                continue
            seen.add(key)
            deduped.append((uname, since))

        self._prune_inactive()
        names = [name for name, _ in deduped]
        self._sync_interest(license_id, names, cycle, part, parts, lookup, limit)
        for name in names:
            key = name.casefold()
            if key not in self._authors:
                if len(self._authors) >= self.max_authors:
                    self._authors.popitem(last=False)
                self._authors[key] = AuthorState(username=name)

        now = self.monotonic()
        # Synchronously warm up to 4 cold authors within a bounded budget; queue any others for background.
        cold = [
            uname
            for uname, _ in deduped
            if self._authors[uname.casefold()].fetched_at == 0.0
            and self._authors[uname.casefold()].next_attempt <= now
        ]
        if cold:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(self.refresh_author(u) for u in cold[:4]),
                        return_exceptions=True,
                    ),
                    timeout=10.0,
                )
            except TimeoutError:
                pass

        results: dict[str, dict[str, Any]] = {}
        for uname, since in deduped:
            author = self._authors.get(uname.casefold(), AuthorState(username=uname))
            if author.last_error == "not_found":
                results[uname] = {"status": "not_found", "latest_id": "", "tweets": []}
                continue
            if author.fetched_at == 0.0:
                results[uname] = {
                    "status": "upstream_error" if author.last_error else "warming",
                    "latest_id": author.latest_id,
                    "tweets": [],
                }
                continue
            stale = (now - author.fetched_at) > TWEET_CACHE_TTL
            if stale and author.last_error:
                results[uname] = {"status": "upstream_error", "latest_id": author.latest_id, "tweets": []}
                continue

            since_int = int(since) if since.isdigit() else 0
            selected: list[dict[str, Any]] = []
            for tweet in author.tweets:
                cid = int(tweet["cursor_id"])
                if since_int > 0 and cid <= since_int:
                    continue
                if since_int == 0 and tweet.get("is_pinned") and len(author.tweets) > 1:
                    continue
                selected.append(self._rewrite_tweet_media(tweet))
            # If since_id is empty, caller just wants latest cursor without replaying old tweets.
            if since_int == 0:
                selected = selected[-1:] if selected else []
            else:
                selected = selected[:max_per_user]
            results[uname] = {
                "status": "ok" if not author.last_error else "degraded",
                "latest_id": author.latest_id,
                "tweets": selected,
            }

        return {
            "server_time": int(self.clock()),
            "recommended_poll_seconds": self.recommended_poll_seconds(),
            "results": results,
        }

    async def get_profile(self, username: str) -> dict[str, Any]:
        clean = normalize_username(username)
        key = clean.casefold()
        now = self.monotonic()
        cached = self._profiles.get(key)
        if cached is not None and (now - cached[0]) < PROFILE_CACHE_TTL:
            self._profiles.move_to_end(key)
            profile = copy.deepcopy(cached[1])
        else:
            profile = await self._singleflight(f"profile:{key}", lambda: self.upstream.fetch_profile(clean))
            self._profiles[key] = (self.monotonic(), copy.deepcopy(profile))
            self._profiles.move_to_end(key)
            while len(self._profiles) > MAX_PROFILES:
                self._profiles.popitem(last=False)

        # Attach latest_tweet_id if already cached or via a quick best-effort timeline lookup.
        author = self._authors.get(key)
        if author is not None and author.latest_id:
            profile["latest_tweet_id"] = author.latest_id
        else:
            try:
                warmed = await asyncio.wait_for(self.refresh_author(clean), timeout=8.0)
                if warmed.latest_id:
                    profile["latest_tweet_id"] = warmed.latest_id
            except (UpstreamError, TimeoutError):
                pass
        if profile.get("avatar"):
            profile["avatar"] = self.media.register(profile["avatar"], "avatar")
        return profile

    async def get_status(self, tweet_id: str, username: str = "") -> dict[str, Any]:
        clean_id = normalize_tweet_id(tweet_id)
        now = self.monotonic()
        cached = self._statuses.get(clean_id)
        if cached is not None and (now - cached[0]) < STATUS_CACHE_TTL:
            self._statuses.move_to_end(clean_id)
            raw = cached[1]
        else:
            raw = await self._singleflight(
                f"status:{clean_id}",
                lambda: self.upstream.fetch_status(clean_id, username=username),
            )
            self._statuses[clean_id] = (self.monotonic(), copy.deepcopy(raw))
            self._statuses.move_to_end(clean_id)
            while len(self._statuses) > MAX_STATUSES:
                self._statuses.popitem(last=False)
        return self._rewrite_tweet_media(raw)

    def stats(self) -> dict[str, Any]:
        self._prune_inactive()
        active_authors = [a for a in self._authors.values() if a.active_licenses]
        failing = [a.username for a in active_authors if a.consecutive_failures >= 2]
        return {
            "online_licenses": len(self._license_authors),
            "active_authors": len(active_authors),
            "cached_authors": len(self._authors),
            "failing_authors": failing[:20],
            "upstream_requests": self.upstream.upstream_requests,
            "recommended_poll_seconds": self.recommended_poll_seconds(),
        }
