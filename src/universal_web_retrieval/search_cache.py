"""Router-local LRU and single-flight for opt-in search reuse."""
import hashlib
import os
import time
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock

from . import config
from .errors import ProviderError


def search_key(query, limit, mode, chain):
    # Include credentials, endpoints and tuning without retaining raw secrets
    # in keys. An unrelated environment change may produce a harmless miss.
    context = (sorted(os.environ.copy().items()),
               [(p.NAME, p.api_key()) for p in chain])
    return hashlib.sha256(repr((query, limit, mode, context)).encode(
        "utf-8", "surrogatepass")).digest()


class SearchCache:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = Lock()
        self.entries = OrderedDict()
        self.pending = {}

    def run(self, key, load, timeout):
        with self.lock:
            cached = self.entries.get(key)
            if cached and cached[0] > self.clock():
                self.entries.move_to_end(key)
                return deepcopy(cached[1])
            self.entries.pop(key, None)
            future = self.pending.get(key)
            leader = future is None
            if leader:
                future = self.pending[key] = Future()

        if not leader:
            try:
                return deepcopy(future.result(timeout=timeout))
            except TimeoutError:
                raise ProviderError("deadline waiting for shared search") from None
            except ProviderError as exc:
                raise deepcopy(exc) from None

        try:
            result = load()
            snapshot = deepcopy(result)
            ttl = config._int_env("UWR_CACHE_TTL", 300)
            size = config._int_env("UWR_CACHE_MAX_ENTRIES", 256)
            # Do not mask recovery by persisting empty or degraded answers.
            complete = all(a["outcome"] == "ok" for a in result.attempts)
            if result.results and complete and ttl > 0 and size > 0:
                with self.lock:
                    self.entries[key] = (self.clock() + ttl, snapshot)
                    while len(self.entries) > size:
                        self.entries.popitem(last=False)
            future.set_result(snapshot)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]
