"""Process-wide, non-blocking admission for upstream calls."""
from collections import Counter
from threading import Lock

from . import config


class Capacity:
    def __init__(self):
        self.lock = Lock()
        self.active = Counter()

    def acquire(self, name):
        total = config._int_env("UWR_MAX_CONCURRENCY", 0)
        per_provider = config._int_env("UWR_PROVIDER_MAX_CONCURRENCY", 0)
        with self.lock:
            if total > 0 and sum(self.active.values()) >= total:
                return False
            if per_provider > 0 and self.active[name] >= per_provider:
                return False
            self.active[name] += 1
            return True

    def release(self, name):
        with self.lock:
            self.active[name] -= 1
            if not self.active[name]:
                del self.active[name]

    def run_reserved(self, name, target, *args):
        try:
            target(*args)
        finally:
            self.release(name)


capacity = Capacity()
