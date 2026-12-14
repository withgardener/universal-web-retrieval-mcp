"""Opt-in circuit breaker for repeated upstream failures."""
import hashlib
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

import httpx

from . import config
from .errors import ProviderError


class CircuitOpen(ProviderError):
    """No upstream request was made."""


@dataclass
class _State:
    credential: bytes
    failures: int = 0
    retry_at: float = 0
    probing: bool = False


class Circuits:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.states = {}

    @contextmanager
    def attempt(self, provider, operation):
        threshold = config._int_env("UWR_CIRCUIT_FAILURES", 0)
        if threshold <= 0:
            yield
            return

        key = (provider.NAME, operation)
        credential = hashlib.sha256((provider.api_key() or "").encode()).digest()
        with self.lock:
            state = self.states.get(key)
            if state is None or state.credential != credential:
                state = self.states[key] = _State(credential)
            if state.probing or self.clock() < state.retry_at:
                raise CircuitOpen("circuit open")
            state.probing = bool(state.retry_at)

        failed = False
        try:
            yield
        except (ProviderError, TimeoutError, ConnectionError, httpx.TransportError) as exc:
            failed = (not isinstance(exc, ProviderError)
                      or exc.auth_failure or getattr(exc, "transient", False))
            raise
        finally:
            with self.lock:
                # Opening replaces the state, so older in-flight completions
                # cannot close a newer circuit or affect rotated credentials.
                if self.states.get(key) is state:
                    state.probing = False
                    state.failures = state.failures + 1 if failed else 0
                    if state.failures >= threshold:
                        delay = max(1, config._int_env("UWR_CIRCUIT_COOLDOWN", 60))
                        self.states[key] = _State(credential, state.failures,
                                                  self.clock() + delay)
                    else:
                        state.retry_at = 0


circuits = Circuits()
