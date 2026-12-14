import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from universal_web_retrieval.circuit import Circuits, CircuitOpen
from universal_web_retrieval.errors import classify_http_error


@patch.dict(os.environ, UWR_CIRCUIT_FAILURES="2", UWR_CIRCUIT_COOLDOWN="10")
class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.pool = Circuits(lambda: self.now)
        self.provider = SimpleNamespace(NAME="test", api_key=lambda: "first")

    def attempt(self):
        return self.pool.attempt(self.provider, "search")

    def upstream_error(self, code=503):
        error = classify_http_error(code, "", authenticated=True)
        with self.assertRaises(type(error)) as raised:
            with self.attempt():
                raise error
        self.assertIs(raised.exception, error)

    def blocked(self):
        with self.assertRaises(CircuitOpen):
            with self.attempt():
                self.fail("unexpected provider call")

    def test_probe_and_recovery(self):
        self.upstream_error()
        self.upstream_error(429)
        self.blocked()
        self.now = 10
        with self.attempt():
            self.blocked()
        self.upstream_error()
        with self.attempt():
            pass

    def test_failed_probe_and_rotation(self):
        self.upstream_error()
        self.upstream_error()
        self.now = 10
        self.upstream_error()
        self.blocked()
        with self.pool.attempt(self.provider, "fetch"):
            pass
        self.provider.api_key = lambda: "second"
        with self.attempt():
            pass

    def test_stale_success_cannot_close_circuit(self):
        with self.attempt():
            self.upstream_error()
            self.upstream_error()
        self.blocked()

    def test_httpx_timeout_opens_circuit(self):
        for _ in range(2):
            with self.assertRaises(httpx.ReadTimeout):
                with self.attempt():
                    raise httpx.ReadTimeout("slow")
        self.blocked()

    def test_request_errors_do_not_trip(self):
        self.upstream_error(400)
        self.upstream_error(404)
        with self.attempt():
            pass
