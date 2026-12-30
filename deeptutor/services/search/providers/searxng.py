"""SearXNG search provider."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any
from urllib.parse import urlparse

import requests

from ..base import BaseSearchProvider
from ..types import Citation, SearchResult, WebSearchResponse
from . import register_provider


class SearxngResponseError(ValueError):
    """The endpoint replied, but not with the SearXNG JSON search schema."""


_CJK_RUN = re.compile(r"[一-鿿]{2,}")
_ASCII_WORD = re.compile(r"[A-Za-z]{2,}")
# Particles glue unrelated words into one run ("常用的技术量化因子"); splitting
# on them keeps each run a meaningful term instead of a phrase-sized haystack.
_CJK_PARTICLES = re.compile(r"[的了是在和与对把跟呢吗吧啊又也就都]")
# Runs of 3+ chars are strong signals (布林带因子, 金融交易); 2-char runs are
# just bigrams (常用, 汇率) — weak alone, meaningful in combination.
_RUN_STRONG_MIN = 3


def _relevance_terms(query: str) -> tuple[list[str], list[str], list[str]]:
    """Split the query into (strong CJK runs, ASCII words, CJK bigrams).

    Bing-style engines mis-segment long Chinese queries — "布林带" can rank
    布 (cloth) dictionary entries first, and near-synonyms like 布林线 only
    share a bigram with the query term. Generic bigrams (常用, 技术) are weak
    signals on their own, so they only count in combination.
    """
    runs: list[str] = []
    bigrams: list[str] = []
    for segment in _CJK_PARTICLES.split(query):
        for run in _CJK_RUN.findall(segment):
            if len(run) >= _RUN_STRONG_MIN:
                runs.append(run)
            bigrams.extend(run[i : i + 2] for i in range(len(run) - 1))
    ascii_terms = [word.lower() for word in _ASCII_WORD.findall(query)]
    return runs, ascii_terms, bigrams


def _filter_on_topic(
    rows: list[dict[str, Any]],
    terms: tuple[list[str], list[str], list[str]],
) -> list[dict[str, Any]]:
    """Keep rows that are recognisably about the query.

    A row survives when it contains a strong CJK run (3+ chars), any ASCII
    query word, or at least two distinct CJK bigrams. Queries with no usable
    terms (empty, punctuation-only, single CJK char) keep every row.
    """
    runs, ascii_terms, bigrams = terms
    if not (runs or ascii_terms or bigrams):
        return list(rows)
    kept: list[dict[str, Any]] = []
    for row in rows:
        text = f"{row.get('title', '')} {row.get('content', '')}".lower()
        if any(run in text for run in runs):
            kept.append(row)
            continue
        if any(term in text for term in ascii_terms):
            kept.append(row)
            continue
        if sum(1 for bigram in bigrams if bigram in text) >= 2:
            kept.append(row)
    return kept


def _query_variants(query: str) -> list[str]:
    """Cache-busting variants of the query, tried when the original SERP is junk.

    cn.bing.com serves per-exact-query cached SERPs, and cold long Chinese
    queries can be pinned to a degraded dictionary page for every client (see
    the 布林带因子 → 布 case). A *different* query string gets a fresh entry —
    and reordering/dropping segments also changes how the engine segments the
    leading term, which is what triggers the dictionary bias. Returns [] when
    the query has no space-separated segments to reshuffle.
    """
    segments = query.split()
    if len(segments) < 2:
        return []
    variants = [" ".join(reversed(segments))]
    if len(segments) > 2:
        variants.append(" ".join(segments[:-1]))
    return variants


# A SERP counts as junk when fewer than this many rows survive the relevance
# gate — then query-variant retries kick in.
_RETRY_SURVIVOR_MIN = 3


def _validate_base_url(base_url: str) -> str:
    normalized = base_url.strip().rstrip("/")
    try:
        parsed = urlparse(normalized if "://" in normalized else f"http://{normalized}")
        valid = parsed.scheme in {"http", "https"} and parsed.hostname
        parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise requests.exceptions.InvalidURL("SearXNG base_url must be a valid HTTP/HTTPS address.")
    return parsed.geturl().rstrip("/")


@register_provider("searxng")
class SearxngProvider(BaseSearchProvider):
    """SearXNG provider."""

    description = "Self-hosted SearXNG endpoint"
    API_KEY_ENV_VARS = ()

    def search(
        self,
        query: str,
        base_url: str = "",
        max_results: int = 5,
        timeout: int = 20,
        **kwargs: Any,
    ) -> WebSearchResponse:
        if not base_url:
            raise ValueError("SearXNG requires base_url")
        endpoint = f"{_validate_base_url(base_url)}/search"
        params = {
            "q": query,
            "format": "json",
        }
        request_kwargs: dict[str, Any] = {"params": params}
        if self.proxy:
            request_kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
        rows, raw_count = self._fetch_rows(endpoint, request_kwargs, timeout)
        # Engine mis-segmentation can rank a full page of dictionary-style
        # entries that share only one character with the query (e.g. 布林带 →
        # 布); relevance-filter before the result cap so the on-topic tail
        # survives instead of the junk prefix. When the original query's SERP
        # is junk, retry cache-busting query variants (new cache entry + new
        # segmentation) and keep the variant with the most on-topic rows.
        rows = _filter_on_topic(rows, _relevance_terms(query))
        if len(rows) < _RETRY_SURVIVOR_MIN and len(rows) < raw_count:
            rows = self._retry_with_variants(
                endpoint, request_kwargs, query, rows, timeout
            )
        citations: list[Citation] = []
        search_results: list[SearchResult] = []
        for idx, row in enumerate(rows[: max(1, min(int(max_results), 10))], 1):
            title = str(row.get("title", ""))
            url = str(row.get("url", ""))
            snippet = str(row.get("content", ""))
            search_results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source=str(row.get("engine", "SearXNG")),
                )
            )
            citations.append(
                Citation(
                    id=idx,
                    reference=f"[{idx}]",
                    url=url,
                    title=title,
                    snippet=snippet,
                    source=str(row.get("engine", "SearXNG")),
                )
            )
        return WebSearchResponse(
            query=query,
            answer="",
            provider="searxng",
            timestamp=datetime.now().isoformat(),
            model="searxng",
            citations=citations,
            search_results=search_results,
            metadata={"finish_reason": "stop"},
        )

    def _fetch_rows(
        self, endpoint: str, request_kwargs: dict[str, Any], timeout: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Run one search request; return (raw rows, raw row count)."""
        params = dict(request_kwargs.get("params") or {})
        resp = requests.get(endpoint, timeout=timeout, **{
            k: v for k, v in request_kwargs.items() if k != "params"
        }, params=params)
        if resp.status_code != 200:
            # Keep the status for diagnostics, without echoing upstream bodies or keys.
            raise requests.HTTPError(
                f"SearXNG API returned HTTP {resp.status_code}.", response=resp
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise SearxngResponseError("SearXNG search did not return valid JSON.") from exc
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SearxngResponseError("SearXNG JSON response is missing a valid results list.")
        return rows, len(rows)

    def _retry_with_variants(
        self,
        endpoint: str,
        request_kwargs: dict[str, Any],
        query: str,
        best: list[dict[str, Any]],
        timeout: int,
    ) -> list[dict[str, Any]]:
        """Try cache-busting query variants; keep the most on-topic SERP.

        ``best`` is the original query's filtered row list — only beaten when a
        variant survives the relevance gate with strictly more rows.
        """
        for variant in _query_variants(query):
            kwargs = dict(request_kwargs)
            kwargs["params"] = {**request_kwargs.get("params", {}), "q": variant}
            try:
                rows, _ = self._fetch_rows(endpoint, kwargs, timeout)
            except (requests.RequestException, SearxngResponseError):
                continue  # a junk original is better than a failed retry
            filtered = _filter_on_topic(rows, _relevance_terms(variant))
            if len(filtered) > len(best):
                best = filtered
                if len(best) >= _RETRY_SURVIVOR_MIN:
                    break
        return best
