"""Provider router: capability -> ordered, configurable provider chain.

Two search modes
----------------
``failover`` (default, unchanged since 0.1.x) walks the chain one provider at a
time and returns the first success. ``fanout`` (opt-in, ``UWR_SEARCH_MODE=fanout``
or ``mode="fanout"`` on one call) queries up to ``UWR_SEARCH_FANOUT`` providers
concurrently, waits ``UWR_FANOUT_GRACE`` seconds for stragglers once the first
one answers, and merges what came back with Reciprocal Rank Fusion
(``fanout.py``). Fan-out trades N× provider quota per search for quality;
failover keeps the per-call cost at one provider. ``web_fetch`` is always
failover.

Chain resolution order
----------------------
1. Per-call ``providers`` (MCP tool argument) — overrides the order for one call.
2. ``UWR_SEARCH_CHAIN`` / ``UWR_FETCH_CHAIN`` — comma-separated names, order is
   the fallback order.
3. Built-in defaults (`anysearch,tavily,ddgs`), which reproduce v0.1.x exactly.

Names that are unknown, lack the capability, or appear in
``UWR_DISABLED_PROVIDERS`` are dropped with ONE warning per distinct chain (the
warning is not repeated on every request). A chain that ends up empty falls back
to the defaults; an explicitly empty/invalid *per-call* override raises
``InvalidInputError`` instead, so "use bocha only" can never silently run the
whole default chain.

Keyed-only providers (Yuanbao, Bocha, DeepSeek, Kimi, Zhipu, Brave) with no key
are skipped as ``skipped:not_configured`` — they never reach the network, so a
missing key can never 401 the chain. AnySearch/Tavily keep their official keyless
behaviour, Jina Reader is genuinely usable keyless (20 RPM) and DDGS has no key
concept, so those are always attempted. Because Jina works without a key it is
deliberately absent from both default chains — it runs only when named.

``deadline`` is an explicit absolute monotonic timestamp (or None). Batch callers
pass ONE shared deadline across all URLs so the overall batch is bounded; single
calls get a fresh deadline per call.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..capacity import capacity
from .. import config
from .. import netguard
from ..circuit import CircuitOpen, circuits
from ..errors import (AuthMode, Capability, InvalidInputError, Provider, ProviderError,
                      SearchResult, FetchResult)
from ..fanout import merge_results
from ..search_cache import SearchCache, search_key
from ..redact import scrub_diagnostic
from . import registry as _registry

log = logging.getLogger("universal_web_retrieval.router")

# (capability, source, dropped) signatures already warned about — one log per chain.
_WARNED: set = set()

FANOUT_PROVIDER_NAME = "fanout"


def _stop_reason(deadline: float, first_ok_at: Optional[float],
                 grace: float) -> str:
    """Why the collector stopped early: ``grace`` or ``deadline``.

    The bounded wait always targeted ``min(deadline, first_ok_at + grace)``, so
    whichever of the two is earlier is the reason we are here.
    """
    if first_ok_at is not None and grace > 0 and first_ok_at + grace <= deadline:
        return "grace"
    return "deadline"


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _mode_name(mode: Any) -> str:
    """AuthMode.value for real enums, ``str`` for anything a test injected."""
    return getattr(mode, "value", None) or str(mode)


def _search_mode(mode: Optional[str]) -> str:
    """Resolve the mode for one search: per-call argument, then UWR_SEARCH_MODE.

    A per-call value that is not a known mode is an input error (like an
    unusable ``providers`` override) rather than a silent fallback.
    """
    if mode is None:
        return config.search_mode()
    value = str(mode).strip().lower()
    if value not in config.SEARCH_MODES:
        raise InvalidInputError(
            f"mode must be one of {', '.join(config.SEARCH_MODES)}")
    return value


def _fanout_call(provider: Provider, query: str, limit: int,
                 budget: float) -> Dict[str, Any]:
    """Run ONE provider search inside a worker thread. Never raises.

    Each call gets its own ``timeout_override`` and touches no router state, so
    concurrent providers cannot interfere with one another. Providers that keep
    per-instance state (Yuanbao's MCP session id / JSON-RPC counter) guard it
    with their own lock and stay correct under concurrent calls.
    """
    started = time.monotonic()
    try:
        with circuits.attempt(provider, Capability.SEARCH):
            result = provider.search(query, limit, timeout_override=budget)
    except CircuitOpen:
        return {"outcome": "skipped:circuit", "finished_at": time.monotonic()}
    except ProviderError as exc:
        return {"outcome": "error", "error": str(exc),
                "auth_failure": bool(getattr(exc, "auth_failure", False)),
                "mode": provider.mode(), "latency_ms": _ms(started),
                "finished_at": time.monotonic()}
    except Exception as exc:  # noqa: BLE001 — one provider's surprise is not the chain's
        return {"outcome": "error", "error": str(exc), "auth_failure": False,
                "mode": provider.mode(), "latency_ms": _ms(started),
                "finished_at": time.monotonic()}
    hits = list(getattr(result, "results", None) or [])
    return {"outcome": "ok", "result": result, "results": len(hits),
            "mode": getattr(result, "mode", None) or provider.mode(),
            "latency_ms": _ms(started), "finished_at": time.monotonic()}


def _fanout_worker(outbox: "queue.Queue[Tuple[str, Dict[str, Any]]]",
                   provider: Provider, query: str, limit: int,
                   budget: float) -> None:
    """Run one provider search and publish ``(name, record)`` to the collector.

    This runs on a DAEMON thread owned by the fan-out call. If the collector
    stops waiting (grace window or deadline) the thread is simply abandoned: it
    finishes whenever it likes, its record lands in a queue nobody reads, and it
    cannot delay interpreter exit. Only public ``threading`` / ``queue`` APIs are
    involved — no ``concurrent.futures`` internals — so this is stable across
    Python versions.
    """
    try:
        record = _fanout_call(provider, query, limit, budget)
    except BaseException as exc:  # noqa: BLE001 — a worker must always report
        record = {"outcome": "error", "error": str(exc), "auth_failure": False,
                  "mode": provider.mode(), "latency_ms": 0,
                  "finished_at": time.monotonic()}
    outbox.put((provider.NAME, record))


class ProviderRouter:
    """Ordered chains per capability. A link is skipped on fallback-eligible
    errors; auth failures are logged loudly (the user's key is misconfigured);
    non-eligible errors abort the chain immediately."""

    def __init__(self, providers: Optional[Dict[str, Provider]] = None) -> None:
        self._registry: Dict[str, Provider] = (dict(providers) if providers is not None
                                               else _registry.build_registry())
        # Optional capability -> list injection point (tests / embedding). When a
        # capability is present here it wins over env chains and the registry.
        self._cache = SearchCache()
        self._providers: Dict[Capability, List[Provider]] = {}

    # ---- chain resolution ---------------------------------------------
    @staticmethod
    def _default_spec(capability: Capability) -> Sequence[str]:
        return (config.DEFAULT_SEARCH_CHAIN if capability == Capability.SEARCH
                else config.DEFAULT_FETCH_CHAIN)

    @staticmethod
    def _env_spec(capability: Capability) -> List[str]:
        return (config.search_chain() if capability == Capability.SEARCH
                else config.fetch_chain())

    def _resolve(self, capability: Capability, names: Sequence[str],
                 *, source: str) -> Tuple[List[Provider], List[str]]:
        """Map names to providers, dropping+reporting anything unusable."""
        disabled = config.disabled_providers()
        kept: List[Provider] = []
        dropped: List[str] = []
        seen = set()
        for raw in names:
            name = str(raw).strip().lower()
            if not name:
                continue
            provider = self._registry.get(name)
            if provider is None:
                dropped.append(f"{name} (unknown provider)")
            elif not provider.supports(capability):
                dropped.append(f"{name} (no {capability.value} capability)")
            elif name in disabled:
                dropped.append(f"{name} (disabled by UWR_DISABLED_PROVIDERS)")
            elif name in seen:
                continue
            else:
                seen.add(name)
                kept.append(provider)
        if dropped:
            signature = (capability.value, source, tuple(dropped))
            if signature not in _WARNED:
                _WARNED.add(signature)
                log.warning("chain[%s] ignoring %s", capability.value, ", ".join(dropped))
        return kept, dropped

    def chain(self, capability: Capability, providers: Optional[Sequence[str]] = None) -> List[Provider]:
        """Resolve the ordered provider list for one capability."""
        if providers is not None:
            kept, dropped = self._resolve(capability, providers, source="call")
            if not kept:
                requested = ", ".join(dropped) if dropped else "<empty list>"
                raise InvalidInputError(
                    f"none of the requested providers can serve {capability.value}: "
                    f"{requested} — available: "
                    f"{', '.join(_registry.providers_for(capability))}")
            return kept
        injected = self._providers.get(capability)
        if injected:
            return list(injected)
        spec = self._env_spec(capability)
        source = "env"
        if not spec:
            spec = list(self._default_spec(capability))
            source = "default"
        kept, _dropped = self._resolve(capability, spec, source=source)
        if not kept:
            # Config amounted to nothing usable: fall back to the built-in chain.
            kept, _ = self._resolve(capability, list(self._default_spec(capability)),
                                    source="fallback-default")
        return kept

    def resolve_names(self, capability: Capability,
                      providers: Optional[Sequence[str]] = None) -> List[str]:
        return [p.NAME for p in self.chain(capability, providers)]

    # ---- capabilities --------------------------------------------------
    def search(self, query: str, limit: int, *, deadline: Optional[float] = None,
               providers: Optional[Sequence[str]] = None,
               mode: Optional[str] = None) -> SearchResult:
        if not query or not query.strip():
            raise InvalidInputError("query must be a non-empty string")
        selected = _search_mode(mode)

        def load():
            if selected == "fanout":
                return self._fanout(query, limit, deadline=deadline, providers=providers)
            return self._walk(Capability.SEARCH, query=query, limit=limit,
                              deadline=deadline, providers=providers)

        # An explicit deadline belongs to this caller alone.
        if deadline is not None or not config.cache_enabled():
            return load()
        chain = self.chain(Capability.SEARCH, providers)
        key = search_key(query, limit, selected, chain)
        return self._cache.run(key, load, config.chain_deadline())

    def fetch(self, url: str, *, deadline: Optional[float] = None,
              providers: Optional[Sequence[str]] = None) -> FetchResult:
        url = (url or "").strip()
        if not url:
            raise InvalidInputError("url must be a non-empty string")
        if not url.lower().startswith(("http://", "https://")):
            raise InvalidInputError(f"unsupported URL scheme: {url[:50]}")
        # Optional opt-in check (WEB_RETRIEVAL_BLOCK_PRIVATE); a no-op by
        # default, so 0.3.0's intranet/localhost fetches keep working.
        netguard.check_url(url)
        result = self._walk(Capability.FETCH, url=url, deadline=deadline,
                            providers=providers)
        self._check_reported_url(result, requested=url)
        return result

    @staticmethod
    def _check_reported_url(result: FetchResult, *, requested: str) -> None:
        """Re-validate a final URL a provider reports after following redirects.

        Only active under ``WEB_RETRIEVAL_BLOCK_PRIVATE`` (``check_url`` is a
        no-op otherwise), so the default keeps 0.3.0 behaviour. Even when
        active, the hop already happened on the provider's network: this can
        only fail closed for the caller. It is not SSRF protection.
        """
        final = (getattr(result, "url", "") or "").strip()
        if not final or final == requested:
            return
        if not final.lower().startswith(("http://", "https://")):
            return
        try:
            netguard.check_url(final)
        except InvalidInputError as exc:
            raise ProviderError(
                f"{result.provider}: redirected to a non-public host: {exc}") from None

    # ---- execution -----------------------------------------------------
    def _walk(self, capability: Capability, *, deadline: Optional[float],
              providers: Optional[Sequence[str]] = None, **kwargs) -> Any:
        chain = self.chain(capability, providers)   # may raise InvalidInputError
        if deadline is None:
            deadline = time.monotonic() + config.chain_deadline()
        attempts: List[Dict[str, str]] = []
        errors: List[str] = []
        # First OK answer that carried no rows. 0.3.1: an empty answer is a real
        # answer, not a failure — we keep walking (a later link may have hits)
        # but if nothing produces hits the call SUCCEEDS with `results: []`
        # instead of reporting "all providers failed".
        empty_result: Optional[Any] = None

        def _skip(name: str, reason: str) -> None:
            attempts.append({"provider": name, "outcome": f"skipped:{reason}"})

        for provider in chain:
            name = provider.NAME
            # Keyed-only providers without a key are skipped before any network
            # call (the `is True` keeps third-party/injected providers working).
            if getattr(provider, "KEYED_ONLY", False) is True and not provider.api_key():
                _skip(name, "not_configured")
                errors.append(f"{name}: skipped (not_configured)")
                continue
            remaining = deadline - time.monotonic()
            if remaining < 0.1:
                _skip(name, "deadline")
                errors.append(f"chain deadline ({config.chain_deadline():.0f}s) "
                              f"reached before {name}")
                break
            if not capacity.acquire(name):
                _skip(name, "capacity")
                errors.append(f"{name}: skipped (capacity)")
                continue
            # Hard upper bound: each attempt gets min(provider timeout, remaining),
            # so one slow provider can never push the walk past the deadline.
            try:
                with circuits.attempt(provider, capability):
                    if capability == Capability.SEARCH:
                        result = provider.search(kwargs["query"], kwargs["limit"],
                                                 timeout_override=remaining)
                    else:
                        result = provider.fetch(kwargs["url"], timeout_override=remaining)
                hits = (list(getattr(result, "results", None) or [])
                        if capability == Capability.SEARCH else None)
                if hits is not None and not hits:
                    # A well-formed SEARCH answer with zero rows: record it and
                    # keep the walk going. The first one is the fallback success.
                    attempts.append({"provider": name, "outcome": "empty"})
                    if empty_result is None:
                        empty_result = result
                        empty_result.attempts = list(attempts)
                    continue
                result.attempts = attempts + [{"provider": name, "outcome": "ok"}]
                return result
            except CircuitOpen:
                _skip(name, "circuit")
                errors.append(f"{name}: skipped (circuit open)")
            except ProviderError as exc:
                attempts.append({"provider": name, "outcome": f"error:{str(exc)[:150]}"})
                errors.append(f"{name}({provider.mode().value}): {str(exc)[:150]}")
                if exc.auth_failure:
                    # Loud, non-suppressible: the user's key is misconfigured.
                    # Scrubbed: a provider that echoes the request must never
                    # put the key into the log.
                    log.error("AUTH FAILURE on %s (mode=%s): %s — check the configured API key",
                              name, provider.mode().value,
                              scrub_diagnostic(str(exc))[:200])
                if not exc.fallback_eligible:
                    break
            except Exception as exc:  # noqa: BLE001 — unknown errors are still chain-eligible
                attempts.append({"provider": name, "outcome": f"error:{str(exc)[:150]}"})
                errors.append(f"{name}: {str(exc)[:150]}")
            finally:
                capacity.release(name)
        if empty_result is not None:
            # At least one link answered OK (with zero rows) and none produced
            # hits: that is a successful empty result, not a chain failure. The
            # trail is rebuilt so it also shows the attempts that came after.
            empty_result.attempts = list(attempts)
            return empty_result
        raise _with_attempts("all providers failed: " + " | ".join(errors), attempts)

    # ---- fan-out -------------------------------------------------------
    def _fanout(self, query: str, limit: int, *, deadline: Optional[float],
                providers: Optional[Sequence[str]]) -> SearchResult:
        """Query up to N eligible providers concurrently, merge with RRF.

        Bound by ONE deadline: every provider runs on its own daemon thread with
        ``remaining`` as its timeout override, each reports one record on a
        shared queue, and the collector stops waiting ``grace`` seconds after the
        first successful answer (optionally the first hit) (``grace == 0`` waits for everyone). A worker still
        running thereafter is recorded as ``skipped:grace`` / ``skipped:deadline``
        while its eventual result is discarded.

        Success needs at least one provider to answer OK (as in failover): if
        every OK answer is empty, the call succeeds with ``results=[]``. Only
        "no provider answered OK" raises. A record is judged by its own finish
        time, so a late successful answer after the grace window (or deadline)
        is skipped even if the collector happened to drain it afterwards. Late
        errors remain visible in the attempt trail for diagnosis.
        """
        chain = self.chain(Capability.SEARCH, providers)   # may raise InvalidInputError
        if deadline is None:
            deadline = time.monotonic() + config.chain_deadline()
        started = time.monotonic()
        grace = config.fanout_grace()
        wait_for_hit = config.fanout_wait_for_hit()
        slots = config.fanout_providers()

        # Plan in chain order. not_configured providers are recorded in attempts
        # but never consume a slot, so they cannot hide a usable provider behind
        # the N cutoff.
        layout: List[Tuple[str, Provider]] = []
        planned: List[Provider] = []
        for provider in chain:
            if getattr(provider, "KEYED_ONLY", False) is True and not provider.api_key():
                layout.append(("skipped", provider))
                continue
            if len(planned) >= slots:
                layout.append(("beyond", provider))
                continue
            layout.append(("run", provider))
            planned.append(provider)

        records: Dict[str, Dict[str, Any]] = {}

        def _attempts() -> List[Dict[str, Any]]:
            """Per-provider trail, one entry each, in chain order."""
            out: List[Dict[str, Any]] = []
            for kind, provider in layout:
                name = provider.NAME
                if kind == "skipped":
                    out.append({"provider": name, "outcome": "skipped:not_configured"})
                    continue
                if kind == "beyond":
                    out.append({"provider": name, "outcome": "skipped:fanout"})
                    continue
                record = records.get(name)
                if record is None:
                    out.append({"provider": name, "outcome": "skipped:deadline"})
                    continue
                if record["outcome"] == "ok":
                    out.append({"provider": name, "outcome": "ok",
                                "results": record["results"],
                                "latency_ms": record["latency_ms"],
                                "mode": _mode_name(record["mode"])})
                elif record["outcome"].startswith("skipped:"):
                    out.append({"provider": name, "outcome": record["outcome"]})
                else:
                    out.append({"provider": name,
                                "outcome": f"error:{record['error'][:150]}"})
            return out

        def _failure_message() -> str:
            errors: List[str] = []
            for kind, provider in layout:
                name = provider.NAME
                if kind == "skipped":
                    errors.append(f"{name}: skipped (not_configured)")
                    continue
                if kind == "beyond":
                    errors.append(f"{name}: skipped (fanout limit)")
                    continue
                record = records.get(name)
                if record is None:
                    continue
                if record["outcome"] == "skipped:capacity":
                    errors.append(f"{name}: skipped (capacity)")
                    continue
                if record["outcome"] == "ok":
                    # Unreachable: any OK record is a success, handled by the
                    # caller before it builds a failure message.
                    continue
                elif record["outcome"] == "skipped:circuit":
                    errors.append(f"{name}: skipped (circuit open)")
                elif record["outcome"] == "skipped:grace":
                    errors.append(f"{name}: skipped (grace elapsed before it answered)")
                elif record["outcome"] == "skipped:deadline":
                    errors.append(f"chain deadline ({config.chain_deadline():.0f}s) "
                                  f"reached before {name}")
                else:
                    errors.append(f"{name}({_mode_name(record['mode'])}): "
                                  f"{record['error'][:150]}")
            return "all providers failed: " + " | ".join(errors)

        # Nothing can run: no eligible provider, or the deadline already passed.
        if not planned:
            raise _with_attempts(_failure_message(), _attempts())
        if deadline - time.monotonic() < 0.1:
            for provider in planned:
                records[provider.NAME] = {"outcome": "skipped:deadline"}
            raise _with_attempts(_failure_message(), _attempts())

        # One daemon thread per selected provider, each publishing exactly one
        # record to a shared queue. N is small (UWR_SEARCH_FANOUT, default 3), so
        # a thread per provider is cheaper and far more portable than managing a
        # pool — and an abandoned daemon thread cannot hold interpreter exit.
        outbox: "queue.Queue[Tuple[str, Dict[str, Any]]]" = queue.Queue()
        for provider in planned:
            budget = deadline - time.monotonic()
            if budget < 0.1:
                outbox.put((provider.NAME, {"outcome": "skipped:deadline"}))
                continue
            if not capacity.acquire(provider.NAME):
                outbox.put((provider.NAME, {"outcome": "skipped:capacity"}))
                continue
            # Reserve before spawning. A worker that outlives grace still
            # occupies its slot until the upstream call actually finishes.
            try:
                threading.Thread(
                    target=capacity.run_reserved,
                    args=(provider.NAME, _fanout_worker, outbox, provider, query, limit, budget),
                    name=f"uwr-fanout-{provider.NAME}", daemon=True,
                ).start()
            except BaseException:
                capacity.release(provider.NAME)
                raise

        first_ok_at: Optional[float] = None
        stopped_by: Optional[str] = None
        received = 0
        while received < len(planned):
            # Drain everything already reported BEFORE deciding to stop: a
            # result that arrived inside the window must not be discarded just
            # because the collector had not looked yet.
            arrived: List[Tuple[str, Dict[str, Any]]] = []
            while True:
                try:
                    arrived.append(outbox.get_nowait())
                except queue.Empty:
                    break
            if not arrived:
                if first_ok_at is None or grace <= 0:
                    wait_until = deadline           # nothing to merge yet (or grace=0)
                else:
                    wait_until = min(deadline, first_ok_at + grace)
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    stopped_by = _stop_reason(deadline, first_ok_at, grace)
                    break
                try:
                    arrived.append(outbox.get(timeout=remaining))
                except queue.Empty:
                    stopped_by = _stop_reason(deadline, first_ok_at, grace)
                    break
            for name, record in arrived:
                received += 1
                records[name] = record
                # Empty replies still count as successes under either policy.
                if (record["outcome"] == "ok" and record["finished_at"] <= deadline
                        and (not wait_for_hit or record["results"] > 0)):
                    finished = record["finished_at"]
                    if first_ok_at is None or finished < first_ok_at:
                        first_ok_at = finished

        for provider in planned:
            if provider.NAME not in records:
                records[provider.NAME] = {
                    "outcome": (f"skipped:{stopped_by or ('grace' if first_ok_at is not None else 'deadline')}")}

        for provider in planned:
            record = records.get(provider.NAME) or {}
            if record.get("auth_failure"):
                # Loud, non-suppressible: the user's key is misconfigured.
                log.error("AUTH FAILURE on %s (mode=%s): %s — check the configured API key",
                          provider.NAME, _mode_name(record.get("mode")),
                          scrub_diagnostic(str(record.get("error", "")))[:200])

        # The window closed at ``min(deadline, first_ok_at + grace)``. A record
        # can reach the queue after that instant and still be picked up by the
        # next drain (it arrived in the same batch as an in-window record), so
        # judge each record by its own finish time: the cut-off must not depend
        # on when the collector got around to looking.
        if first_ok_at is not None and grace > 0:
            cut_off = min(deadline, first_ok_at + grace)
        else:
            cut_off = deadline
        late_reason = _stop_reason(deadline, first_ok_at, grace)
        for name, record in list(records.items()):
            finished = record.get("finished_at")
            # Late successful answers are excluded from the merge. Preserve late
            # errors in the attempt trail: they are diagnostic and never merge.
            if (record.get("outcome") == "ok" and finished is not None
                    and finished > cut_off):
                records[name] = {"outcome": f"skipped:{late_reason}"}

        answered = [provider.NAME for provider in planned
                    if records.get(provider.NAME, {}).get("outcome") == "ok"]
        if not answered:
            raise _with_attempts(_failure_message(), _attempts())

        contributors = [(name, records[name]["result"].results, records[name]["mode"])
                        for name in answered if records[name]["results"]]
        rows = (merge_results([(name, hits) for name, hits, _mode in contributors], limit)
                if contributors else [])

        # No hits is not a failure: every OK provider simply answered with an
        # empty list, which is what failover returns in the same situation.
        # Only "no provider answered OK at all" raises (above).
        mode_names = sorted({_mode_name(records[name]["mode"]) for name in answered})
        if len(mode_names) > 1:
            result_mode = AuthMode.MIXED
        else:
            first_mode = records[answered[0]]["mode"]
            result_mode = first_mode if isinstance(first_mode, AuthMode) else AuthMode(first_mode)

        return SearchResult(results=rows, provider=FANOUT_PROVIDER_NAME, mode=result_mode,
                            latency_ms=_ms(started), attempts=_attempts())


def _with_attempts(message: str, attempts: List[Dict[str, Any]]) -> ProviderError:
    """Attach the attempt trail to a chain-level failure (surfaced by the tools)."""
    err = ProviderError(message)
    err.attempts = attempts
    return err
