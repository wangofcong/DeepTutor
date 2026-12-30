"""SearXNG provider relevance gate.

Bing-style engines mis-segment long Chinese queries — "布林带" ranks 布 (cloth)
dictionary entries first — and the mis-segmented prefix can crowd out every
on-topic row. The provider filters rows that are recognisably about the query
(full CJK run, an ASCII query word, or ≥2 distinct CJK bigrams) before
applying the result cap.
"""

from __future__ import annotations

import requests

from deeptutor.services.search.providers.searxng import (
    SearxngProvider,
    _filter_on_topic,
    _relevance_terms,
)


class _FakeResponse:
    status_code = 200

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def json(self) -> dict:
        return {"results": self._rows}


def _row(title: str, content: str = "", url: str = "https://example.com") -> dict:
    return {"title": title, "content": content, "url": url, "engine": "bing"}


def test_relevance_terms_split_cjk_runs_into_runs_ascii_and_bigrams() -> None:
    runs, ascii_terms, bigrams = _relevance_terms("布林带因子 量化交易 BOLL")
    assert runs == ["布林带因子", "量化交易"]
    assert "布林" in bigrams and "林带" in bigrams  # 布林线 shares 布林
    assert "量化" in bigrams and "交易" in bigrams
    assert ascii_terms == ["boll"]
    assert _relevance_terms("！？。") == ([], [], [])  # punctuation-only query


def test_filter_drops_dictionary_bias_and_keeps_relevant_tail() -> None:
    terms = _relevance_terms("布林带因子 定义 使用方法 量化交易")
    rows = [
        _row("布（汉语文字）_百度百科", "布的本义指麻布，后引申为棉麻等"),
        _row("布 bù - 漢典", "古代錢幣，外府掌邦布之出入"),
        _row("布料_百度百科", "服装面料、装饰织物和工业用布"),
        _row("最详细的布林线（BOLL）技术指标讲解", "布林线是量化交易常用的技术指标"),
        _row("什么是量化交易？", "量化交易通过数学模型自动执行交易策略"),
    ]
    kept = _filter_on_topic(rows, terms)
    assert [row["title"] for row in kept] == [
        "最详细的布林线（BOLL）技术指标讲解",
        "什么是量化交易？",
    ]


def test_filter_drops_generic_bigram_single_hits() -> None:
    # 常用 is a bigram of "常用的技术量化因子" but only a weak single hit on
    # 常用字 dictionary rows — one bigram alone must not keep a row.
    terms = _relevance_terms("常用的技术量化因子 金融交易")
    rows = [
        _row("常用字_百度百科", "常用字是汉语中经常使用的汉字"),
        _row("现代汉语常用字表 · 常用字 — 漢典", "常用字 (2500字)"),
        _row("量化因子在金融交易中的应用", "常见的量化因子包括动量、波动率等"),
    ]
    kept = _filter_on_topic(rows, terms)
    assert [row["title"] for row in kept] == ["量化因子在金融交易中的应用"]


def test_filter_keeps_english_results_for_chinese_queries() -> None:
    terms = _relevance_terms("AI 人工智能 主要技术分支")
    rows = [_row("What is artificial intelligence (AI)? - IBM", "AI explained")]
    assert [row["title"] for row in _filter_on_topic(rows, terms)] == [
        "What is artificial intelligence (AI)? - IBM"
    ]


def test_provider_search_filters_before_result_cap(monkeypatch) -> None:
    rows = [_row(f"布（{i}）", "布的意思") for i in range(10)] + [
        _row("布林线技术指标详解", "布林带是量化交易常用指标"),
        _row("BOLL 指标使用方法", "上轨中轨下轨构成布林通道"),
    ]
    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get",
        lambda *args, **kwargs: _FakeResponse(rows),
    )
    response = SearxngProvider().search(
        "布林带因子 定义 使用方法 量化交易", base_url="http://127.0.0.1:8888", max_results=10
    )
    assert [r.title for r in response.search_results] == [
        "布林线技术指标详解",
        "BOLL 指标使用方法",
    ]
    # Citations are renumbered from 1 after filtering.
    assert [c.id for c in response.citations] == [1, 2]


def test_provider_search_keeps_all_rows_without_usable_terms(monkeypatch) -> None:
    rows = [_row("Result A"), _row("Result B")]
    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get",
        lambda *args, **kwargs: _FakeResponse(rows),
    )
    response = SearxngProvider().search("布", base_url="http://127.0.0.1:8888")
    assert len(response.search_results) == 2


def test_provider_retries_query_variants_on_junk_serp(monkeypatch) -> None:
    """布林带因子 定义 → dictionary junk; the reordered variant gets good rows."""
    junk = [_row(f"布（{i}）", "布的意思") for i in range(10)]
    good = [
        _row("布林线（BOLL）技术指标详解", "布林带因子是量化交易常用指标"),
        _row("BOLL 指标使用方法", "上轨中轨下轨构成布林通道"),
        _row("量化交易中的布林带因子", "布林带因子定义与计算"),
    ]
    seen_queries: list[str] = []

    def fake_get(url, timeout=None, params=None, **kwargs):
        seen_queries.append(params["q"])
        return _FakeResponse(junk if params["q"] == "布林带因子 定义" else good)

    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get", fake_get
    )
    response = SearxngProvider().search(
        "布林带因子 定义", base_url="http://127.0.0.1:8888", max_results=10
    )
    assert seen_queries == ["布林带因子 定义", "定义 布林带因子"]
    # "BOLL 指标使用方法" shares only one bigram (布林) with the variant's
    # terms, so the gate drops it — the two run-matching rows survive.
    assert [r.title for r in response.search_results] == [
        "布林线（BOLL）技术指标详解",
        "量化交易中的布林带因子",
    ]


def test_provider_no_retry_when_survivors_sufficient(monkeypatch) -> None:
    good = [
        _row(f"布林线指标讲解（{i}）", "布林带因子是量化交易常用指标") for i in range(4)
    ]
    calls: list[str] = []

    def fake_get(url, timeout=None, params=None, **kwargs):
        calls.append(params["q"])
        return _FakeResponse(good)

    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get", fake_get
    )
    SearxngProvider().search(
        "布林带因子 定义", base_url="http://127.0.0.1:8888"
    )
    assert calls == ["布林带因子 定义"]


def test_provider_no_retry_for_single_segment_query(monkeypatch) -> None:
    junk = [_row(f"布（{i}）", "布的意思") for i in range(10)]
    calls: list[str] = []

    def fake_get(url, timeout=None, params=None, **kwargs):
        calls.append(params["q"])
        return _FakeResponse(junk)

    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get", fake_get
    )
    SearxngProvider().search("布林带因子定义使用方法", base_url="http://127.0.0.1:8888")
    assert calls == ["布林带因子定义使用方法"]


def test_provider_keeps_original_survivors_when_variants_stay_junk(monkeypatch) -> None:
    junk = [_row(f"布（{i}）", "布的意思") for i in range(10)]
    # The relevance gate rescues these two on-topic rows from the junk SERP.
    junk[5] = _row("布林线（BOLL）技术指标详解", "布林带因子是量化交易常用指标")
    junk[6] = _row("量化交易中的布林带因子", "布林带因子定义与计算")
    calls: list[str] = []

    def fake_get(url, timeout=None, params=None, **kwargs):
        calls.append(params["q"])
        return _FakeResponse(junk)

    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get", fake_get
    )
    response = SearxngProvider().search(
        "布林带因子 定义 使用方法 量化交易", base_url="http://127.0.0.1:8888"
    )
    # Original + 2 variants (reversed, drop-last), all junk → original kept.
    assert len(calls) == 3
    assert len(response.search_results) == 2


def test_provider_retry_survives_transient_fetch_errors(monkeypatch) -> None:
    junk = [_row(f"布（{i}）", "布的意思") for i in range(10)]
    # Two on-topic rows buried in the junk SERP — the gate rescues them.
    junk[5] = _row("布林线（BOLL）技术指标详解", "布林带因子是量化交易常用指标")
    junk[6] = _row("量化交易中的布林带因子", "布林带因子定义与计算")
    calls: list[str] = []

    def fake_get(url, timeout=None, params=None, **kwargs):
        calls.append(params["q"])
        if params["q"] == "使用方法 定义 布林带因子":
            raise requests.ConnectionError("boom")
        return _FakeResponse(junk)

    monkeypatch.setattr(
        "deeptutor.services.search.providers.searxng.requests.get", fake_get
    )
    response = SearxngProvider().search(
        "布林带因子 定义 使用方法", base_url="http://127.0.0.1:8888"
    )
    # Original + reversed (connection error, swallowed) + drop-last variant.
    assert calls == ["布林带因子 定义 使用方法", "使用方法 定义 布林带因子", "布林带因子 定义"]
    assert len(response.search_results) == 2
