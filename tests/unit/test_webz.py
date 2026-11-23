import unittest
from unittest.mock import MagicMock, patch

from universal_web_retrieval.errors import Capability, ProviderError
from universal_web_retrieval.providers.webz import WebzProvider


class TestWebzProvider(unittest.TestCase):
    def setUp(self):
        self.p = WebzProvider()

    def _mock_response(self, payload, status=200):
        m = MagicMock()
        m.status_code = status
        m.json.return_value = payload
        m.text = str(payload)
        return m

    def test_capabilities_search_only(self):
        assert self.p.supports(Capability.SEARCH)
        assert not self.p.supports(Capability.FETCH)

    def test_keyed_only(self):
        assert self.p.KEYED_ONLY is True

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_search_success(self, mock_get):
        mock_get.return_value = self._mock_response({
            "posts": [
                {"title": "Tesla news", "url": "https://example.com/1",
                 "text": "Tesla announced..."},
                {"title": "Second", "url": "https://example.com/2",
                 "text": "Another story"},
            ],
            "total_results": 2,
            "requests_left": 990,
        })
        r = self.p.search("tesla", 5)
        self.assertEqual(len(r.results), 2)
        self.assertEqual(r.results[0]["title"], "Tesla news")
        self.assertEqual(r.provider, "webz")
        args, kwargs = mock_get.call_args
        self.assertIn("api.webz.io", args[0])
        self.assertEqual(kwargs["params"]["q"], "tesla")
        self.assertEqual(kwargs["params"]["size"], 5)

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_search_empty_results(self, mock_get):
        mock_get.return_value = self._mock_response({"posts": []})
        r = self.p.search("nonexistent-xyz", 5)
        self.assertEqual(r.results, [])

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_search_snippet_truncation(self, mock_get):
        long_text = "x" * 600
        mock_get.return_value = self._mock_response({
            "posts": [{"title": "T", "url": "https://x", "text": long_text}],
        })
        r = self.p.search("q", 5)
        self.assertLessEqual(len(r.results[0]["snippet"]), 500)

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_401_raises_auth_failure(self, mock_get):
        mock_get.return_value = self._mock_response("unauthorized", status=401)
        with patch.dict('os.environ', {'WEBZ_API_TOKEN': 'bad-token'}):
            with self.assertRaises(ProviderError) as cm:
                self.p.search("q", 5)
        self.assertTrue(cm.exception.auth_failure)

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_fetch_not_supported(self, mock_get):
        with self.assertRaises(ProviderError):
            self.p.fetch("https://x")

    @patch('universal_web_retrieval.providers.webz.httpx.get')
    def test_missing_posts_key_malformed(self, mock_get):
        mock_get.return_value = self._mock_response({"weird": 1})
        with self.assertRaises((ProviderError, KeyError, TypeError, AttributeError)):
            self.p.search("q", 5)

    def test_api_key_from_env(self):
        with patch.dict('os.environ', {'WEBZ_API_TOKEN': 'tok123'}):
            self.assertEqual(self.p.api_key(), 'tok123')


if __name__ == '__main__':
    unittest.main()
