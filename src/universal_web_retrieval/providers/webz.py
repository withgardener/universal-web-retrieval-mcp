"""Webz.io News Search — official API, keyed (Bearer) only.

Official interface (docs: https://docs.webz.io/docs/webz/news, verified 2026-11-23):
  GET https://api.webz.io/api/news
      ?token=*** | Authorization: Bearer ***
      &q=<natural-language or boolean query>
      &ts=<unix ms start of window> (default 3 days ago)
      &size=<1..100> (default 100)
      &sort=<crawled|relevancy|published|...>
      &order=<asc|desc>
  Response: {"posts":[{"uuid","url","title","text","language","published","thread":{...}}],
             "next","total_results","more_results_available","requests_left","warnings"}

This is the same Webz.io News Search that ships as a hosted MCP server at
https://news-search-mcp.webz.io/mcp — the REST endpoint is the same product,
just called directly rather than through the MCP wrapper.

Auth: WEBZ_API_TOKEN (required — missing or invalid token returns 401).
"""
from __future__ import annotations

import httpx

from .. import config
from ..errors import (AuthMode, Capability, FetchResult, Provider, ProviderError,
                      SearchResult, classify_http_error, result_container)


class WebzProvider(Provider):
    NAME = "webz"
    CAPABILITIES = frozenset({Capability.SEARCH})
    KEYED_ONLY = True
    KIND = "search"
    TIMEOUT_CONFIG = staticmethod(config.webz_timeout)

    def api_key(self) -> str:
        return config.webz_api_key()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key()}"}

    def search(self, query: str, limit: int, timeout_override: float | None = None) -> SearchResult:
        def _call() -> SearchResult:
            params = {
                "q": query,
                "size": min(limit, 100),
                "sort": "relevancy",
                "order": "desc",
            }
            resp = httpx.get("https://api.webz.io/api/news",
                             params=params, headers=self._headers(),
                             timeout=self._timeout(timeout_override))
            if resp.status_code >= 400:
                raise classify_http_error(resp.status_code, resp.text,
                                          authenticated=(self.mode() == AuthMode.KEYED))
            rows = []
            for post in result_container(resp.json(), "posts", provider=self.NAME):
                snippet = str(post.get("text", "") or post.get("description", ""))
                # Truncate long article text to something reasonable for a search hit.
                if len(snippet) > 500:
                    snippet = snippet[:497].rstrip() + "…"
                rows.append({
                    "title": str(post.get("title", "")),
                    "url": str(post.get("url", "")),
                    "snippet": snippet,
                })
            return SearchResult(results=rows, provider=self.NAME, mode=self.mode())
        result, elapsed = self._timed(_call)
        result.latency_ms = elapsed
        return result

    def fetch(self, url: str, timeout_override: float | None = None) -> FetchResult:
        raise ProviderError("webz: fetch capability not offered by this provider")
