import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from universal_web_retrieval.search_cache import SearchCache, search_key
from universal_web_retrieval.errors import ProviderError


def answer():
    return SimpleNamespace(results=[{"title": "original"}], attempts=[{"outcome": "ok"}])


@patch.dict(os.environ, UWR_CACHE_TTL="5", UWR_CACHE_MAX_ENTRIES="2")
class CacheTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.cache = SearchCache(lambda: self.now)
        self.load = Mock(side_effect=answer)

    def run_search(self, key):
        return self.cache.run(key, self.load, 2)

    def test_copy_expiry_and_lru(self):
        self.run_search("a").results.clear()
        self.run_search("b")
        self.assertTrue(self.run_search("a").results)
        self.run_search("c")
        self.run_search("b")
        self.assertEqual(self.load.call_count, 4)
        self.now = 5
        self.run_search("b")
        self.assertEqual(self.load.call_count, 5)

    def test_errors_empty_and_degraded_answers_retry(self):
        bad = answer()
        bad.attempts.append({"outcome": "skipped:grace"})
        self.load.side_effect = [ProviderError("oops"), bad,
                                 SimpleNamespace(results=[], attempts=[]), answer()]
        with self.assertRaises(ProviderError):
            self.run_search("a")
        for _ in range(3):
            self.run_search("a")
        self.assertEqual(self.load.call_count, 4)

    def test_follower_shares_inflight_even_without_ttl(self):
        os.environ["UWR_CACHE_TTL"] = "0"
        started, release, joined = Event(), Event(), Event()

        def load():
            started.set()
            self.assertTrue(release.wait(3))
            return answer()

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.cache.run, "q", load, 2)
            self.assertTrue(started.wait(2))
            future = self.cache.pending["q"]
            original = future.result

            def wait(timeout):
                joined.set()
                return original(timeout)

            with patch.object(future, "result", wait):
                second = pool.submit(self.run_search, "q")
                self.assertTrue(joined.wait(2))
                release.set()
                self.assertIsNot(first.result(), second.result())
        self.load.assert_not_called()
        self.assertFalse(self.cache.pending)

    def test_key_isolation(self):
        a = SimpleNamespace(NAME="a", api_key=lambda: "key")
        b = SimpleNamespace(NAME="b", api_key=lambda: "")
        key = search_key("q", 2, "fanout", [a, b])
        self.assertNotEqual(key, search_key("q", 2, "fanout", [b, a]))
        self.assertNotEqual(key, search_key("q", 2, "failover", [a, b]))
        a.api_key = lambda: "rotated"
        self.assertNotEqual(key, search_key("q", 2, "fanout", [a, b]))
