import os
import unittest
from threading import Event, Thread
from unittest.mock import patch

from universal_web_retrieval.capacity import Capacity


@patch.dict(os.environ, UWR_MAX_CONCURRENCY="2", UWR_PROVIDER_MAX_CONCURRENCY="1")
class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.pool = Capacity()

    def test_global_and_per_provider(self):
        self.assertTrue(self.pool.acquire("a"))
        self.assertFalse(self.pool.acquire("a"))
        self.assertTrue(self.pool.acquire("b"))
        self.assertFalse(self.pool.acquire("c"))
        self.pool.release("a")
        self.assertTrue(self.pool.acquire("c"))

    def test_worker_retains_slot_until_exit(self):
        release = Event()
        self.assertTrue(self.pool.acquire("slow"))
        worker = Thread(target=self.pool.run_reserved, args=("slow", release.wait, 3))
        worker.start()
        try:
            self.assertFalse(self.pool.acquire("slow"))
        finally:
            release.set()
            worker.join(3)
        self.assertTrue(self.pool.acquire("slow"))

    def test_exception_releases_slot(self):
        self.assertTrue(self.pool.acquire("bad"))
        with self.assertRaises(ValueError):
            self.pool.run_reserved("bad", int, "invalid")
        self.assertFalse(self.pool.active)
