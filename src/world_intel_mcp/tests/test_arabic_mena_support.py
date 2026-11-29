"""Regression tests for word-boundary country matching and Arabic/MENA support."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from click.testing import CliRunner

from world_intel_mcp import cli
from world_intel_mcp.analysis.classifier import classify_event
from world_intel_mcp.analysis.clustering import _tokenize, cluster_articles
from world_intel_mcp.analysis.entities import extract_entities
from world_intel_mcp.config.countries import match_country_by_name
from world_intel_mcp.fetcher import Fetcher
from world_intel_mcp.sources import geocode, infrastructure, intelligence, military, news
from world_intel_mcp.sources.news import (
    ARABIC_MENA_FEEDS,
    _RSS_FEEDS,
    fetch_news_feed,
    fetch_trending_keywords,
)
from world_intel_mcp.tools import society


def _iso3s(result: dict) -> set[str]:
    return {c["iso3"] for c in result["entities"]["countries"]}


def test_classifier_arabic_prefixes_and_punctuation_boundaries() -> None:
    # Contracted لل + article stem ("للجيش"), bare ("جيش"), definite ("الجيش"), clitic+article ("والجيش")
    for text in ("تعزيزات للجيش", "جيش", "الجيش", "والجيش"):
        res = classify_event(text)
        assert res["primary_category"] == "military", text

    # Exclamation and Arabic question mark boundaries
    assert classify_event("قصف!")["primary_category"] == "military"
    assert classify_event("قصف؟")["primary_category"] == "military"

    # Embedded substrings inside longer words must not fire
    assert classify_event("مقصفة المدرسة")["primary_category"] == "unclassified"
    assert classify_event("مُقصف الجامعة")["primary_category"] == "unclassified"


def test_clustering_diacritics_normalized_before_word_extraction() -> None:
    articles = [
        {"title": "قَصْف غَزَّة مستمر"},
        {"title": "قصف غزة مستمر"},
    ]
    clusters = cluster_articles(articles, similarity_threshold=0.8)
    assert len(clusters) == 1
    assert clusters[0]["member_count"] == 2


def test_entities_arabic_honors_include_extended_mena_and_overlap_specificity() -> None:
    # Extended-only MENA country excluded by default, included when requested
    assert _iso3s(extract_entities("قطر", include_extended_mena=False)) == set()
    assert _iso3s(extract_entities("قطر", include_extended_mena=True)) == {"QAT"}

    # Tier-1 Arabic countries remain enabled regardless of include_extended_mena
    assert _iso3s(extract_entities("سوريا؟", include_extended_mena=False)) == {"SYR"}

    # Overlapping span: "جنوب السودان" must resolve only to SSD (never also SDN)
    assert _iso3s(extract_entities("جنوب السودان", include_extended_mena=True)) == {"SSD"}
    assert _iso3s(extract_entities("جنوب السودان", include_extended_mena=False)) == set()

    # Separate non-overlapping mentions keep both Sudan and South Sudan
    assert _iso3s(
        extract_entities("السودان وجنوب السودان", include_extended_mena=True)
    ) == {"SDN", "SSD"}
    assert _iso3s(
        extract_entities("السودان وجنوب السودان", include_extended_mena=False)
    ) == {"SDN"}


def test_match_country_by_name_boundaries_and_arabic_clitics() -> None:
    # Substring collision guards
    assert match_country_by_name("Niger") == "NER"
    assert match_country_by_name("Nigeria") == "NGA"
    assert match_country_by_name("UK") == "GBR"
    assert match_country_by_name("Ukraine") == "UKR"
    assert match_country_by_name("in") is None

    # Punctuation boundaries outside basic ASCII commas/periods
    assert match_country_by_name("Iran!") == "IRN"
    assert match_country_by_name("مصر؟") == "EGY"

    # Single Arabic clitics without article and clitic+article / contracted لل forms
    assert match_country_by_name("ومصر") == "EGY"
    assert match_country_by_name("بمصر") == "EGY"
    assert match_country_by_name("والعراق") == "IRQ"
    assert match_country_by_name("للعراق") == "IRQ"
    assert match_country_by_name("جنوب السودان") == "SSD"


@respx.mock
@pytest.mark.asyncio
async def test_arabic_mena_category_registered_in_default_news_and_mcp_schema(
    fetcher: Fetcher,
) -> None:
    assert "arabic_mena" in _RSS_FEEDS
    assert _RSS_FEEDS["arabic_mena"] == ARABIC_MENA_FEEDS

    # MCP tool schema exposes arabic_mena
    news_tool = next(t for t in society.TOOLS if t.name == "intel_news_feed")
    enum_vals = news_tool.inputSchema["properties"]["category"]["enum"]
    assert "arabic_mena" in enum_vals

    # Unfiltered fetch_news_feed includes arabic_mena
    rss_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>F</title>'
        "<item><title>تطورات غزة</title><link>https://example.com/1</link></item>"
        "</channel></rss>"
    )
    respx.route().mock(return_value=httpx.Response(200, text=rss_doc))
    unfiltered = await fetch_news_feed(fetcher, category=None, limit=500)
    assert "arabic_mena" in unfiltered["categories_fetched"]


def test_cli_accepts_arabic_mena_category(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORLD_INTEL_CACHE_DB", str(tmp_path / "cli-cache.db"))
    monkeypatch.setattr(cli, "_fetcher", None)

    async def _fake_feed(f, category=None, limit=30):
        return {
            "count": 1,
            "categories_fetched": [category],
            "items": [
                {
                    "title": "تطورات إقليمية",
                    "feed_name": "aljazeera_ar",
                    "category": category,
                    "published": "2026-11-29T08:00:00Z",
                }
            ],
        }

    monkeypatch.setattr(news, "fetch_news_feed", _fake_feed)
    res = CliRunner().invoke(cli.main, ["news", "--category", "arabic_mena"])
    assert res.exit_code == 0, res.output
    assert "arabic_mena" in res.output


@pytest.mark.asyncio
async def test_trending_keywords_filters_attached_clitic_arabic_stopwords(
    fetcher: Fetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake_feed(f, category=None, limit=200):
        return {
            "items": [
                {"title": "وقال مسؤول هدنة غزة؛ قال مصدر"},
                {"title": "وقال وزير هدنة غزة"},
                {"title": "وقال متحدث هدنة غزة"},
            ]
        }

    monkeypatch.setattr(news, "fetch_news_feed", _fake_feed)
    result = await fetch_trending_keywords(fetcher, min_count=2)
    words = {entry["word"] for entry in result["keywords"]}
    assert "وقال" not in words
    assert "قال" not in words
    assert {"هدنة", "غزة"} <= words


@pytest.mark.asyncio
async def test_geocode_bilingual_ar_deduplicates_terms(
    fetcher: Fetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def _fake_get_json(url, source, params=None, **kwargs):
        lang = (params or {}).get("accept-language", "")
        calls.append(lang)
        if lang == "ar":
            return {"address": {"city": "الدوحة", "country": "قطر"}}
        return {"address": {"city": "Doha", "country": "Qatar"}}

    monkeypatch.setattr(fetcher, "get_json", _fake_get_json)
    place = await geocode.fetch_place_context(fetcher, 25.2854, 51.5310, bilingual_ar=True)
    assert calls == ["", "en", "ar"]
    assert "Doha" in place["terms"]
    assert "الدوحة" in place["terms"]
    assert place["bilingual_query"] == "(Doha OR الدوحة)"


def test_classifier_multiword_arabic_definite_articles() -> None:
    assert classify_event("غارة جوية")["primary_category"] == "military"
    definite = classify_event("الغارة الجوية")
    assert definite["primary_category"] == "military"
    assert definite["severity"] > 0
    assert classify_event("أزمة الديون")["primary_category"] == "economic"
    assert classify_event("الغاز المسيل للدموع")["primary_category"] == "social_unrest"


def test_clustering_clitic_expansion_three_char_stems() -> None:
    toks = _tokenize("وقصف متواصل")
    assert toks == {"قصف", "متواصل"}
    assert "اشنطن" not in _tokenize("واشنطن تعلن")
    short_clusters = cluster_articles(
        [
            {"title": "قصف متواصل"},
            {"title": "وقصف متواصل"},
        ],
        similarity_threshold=0.8,
    )
    assert len(short_clusters) == 1
    assert short_clusters[0]["member_count"] == 2

    clusters = cluster_articles(
        [
            {"title": "قصف متواصل على قطاع غزة"},
            {"title": "وقصف متواصل على قطاع غزة"},
        ],
        similarity_threshold=0.8,
    )
    assert len(clusters) == 1
    assert clusters[0]["member_count"] == 2


def test_clustering_protected_roots_with_contracted_and_attached_clitics() -> None:
    # Contracted prefix before protected lam-root ("للبنان" -> "لبنان") vs definite stem ("للجيش" -> "جيش")
    assert _tokenize("لبنان") == {"لبنان"}
    assert _tokenize("للبنان") == {"لبنان"}
    assert _tokenize("وللبنان") == {"لبنان"}
    assert _tokenize("للجيش") == {"جيش"}

    lebanon_clusters = cluster_articles(
        [
            {"title": "مساعدات لبنان"},
            {"title": "مساعدات للبنان"},
        ],
        similarity_threshold=0.8,
    )
    assert len(lebanon_clusters) == 1
    assert lebanon_clusters[0]["member_count"] == 2

    # Protected waw-root ("وفاة" / "ووفاة" -> "وفاه") while preserving "وقصف" -> "قصف"
    assert _tokenize("وفاة") == {"وفاه"}
    assert _tokenize("ووفاة") == {"وفاه"}
    assert _tokenize("الوفاة") == {"وفاه"}
    assert _tokenize("وقصف") == {"قصف"}

    wafah_clusters = cluster_articles(
        [
            {"title": "وفاة"},
            {"title": "ووفاة"},
        ],
    )
    assert len(wafah_clusters) == 1
    assert wafah_clusters[0]["member_count"] == 2


def test_entities_south_sudan_strict_guard_does_not_leak_extended_mena() -> None:
    assert _iso3s(
        extract_entities(
            "South Sudan وقطر",
            strict_compound_guard=True,
            include_extended_mena=False,
        )
    ) == {"SSD"}
    assert _iso3s(
        extract_entities(
            "South Sudan and Qatar",
            strict_compound_guard=True,
            include_extended_mena=False,
        )
    ) == {"SSD"}
    assert _iso3s(
        extract_entities(
            "South Sudan وقطر",
            strict_compound_guard=True,
            include_extended_mena=True,
        )
    ) == {"SSD", "QAT"}


def test_entities_repeated_arabic_mentions_linear_scaling() -> None:
    import time

    t0 = time.perf_counter()
    res = extract_entities("سوريا " * 5000, include_extended_mena=False)
    elapsed = time.perf_counter() - t0
    assert _iso3s(res) == {"SYR"}
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_focal_points_resolves_extended_mena_country_display_name(
    fetcher: Fetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(timezone.utc)
    news_published = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    outage_start = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _fake_news(f, limit=100):
        return {
            "items": [
                {
                    "title": "Qatar announces reforms",
                    "published": news_published,
                }
            ]
        }

    async def _fake_mil(f):
        return {"theaters": {}}

    async def _fake_outages(f):
        return {
            "outages": [
                {
                    "countries": ["Qatar"],
                    "start": outage_start,
                    "is_ongoing": True,
                }
            ]
        }

    async def _fake_acled(f, params=None, **kwargs):
        return {"data": []}

    monkeypatch.setattr(news, "fetch_news_feed", _fake_news)
    monkeypatch.setattr(military, "fetch_theater_posture", _fake_mil)
    monkeypatch.setattr(infrastructure, "fetch_internet_outages", _fake_outages)
    monkeypatch.setattr(intelligence, "acled_query", _fake_acled)

    result = await intelligence.fetch_focal_points(fetcher)
    entities = {fp["entity"] for fp in result["focal_points"]}
    assert "Qatar" in entities
    assert "QAT" not in entities

