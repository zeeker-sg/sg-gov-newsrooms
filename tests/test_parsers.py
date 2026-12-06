"""Parser tests against saved real pages in tests/fixtures/ (bs4 + lxml + stdlib XML)."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from conftest import ALL_NEWS_MODULES, load_module, read_fixture_bytes

agc = load_module("agc_news")
ipos = load_module("ipos_news")
judiciary = load_module("judiciary_news")
mlaw = load_module("mlaw_news")


def _page(fixture: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=read_fixture_bytes(fixture))

    return handler


def test_agc_article_parsing(mock_client) -> None:
    art = agc.fetch_article(
        "https://www.agc.gov.sg/newsroom/x/", mock_client(_page("agc_article.html"))
    )
    assert art["title"].startswith("16th China-ASEAN Prosecutors General Conference 2026")
    assert art["published_date"] == "2026-10-22"
    assert len(art["content_text"]) > 5000
    # nav/footer/form chrome is stripped from the extracted body
    assert "\n\n" in art["content_text"]


def test_ipos_article_parsing(mock_client) -> None:
    art = ipos.fetch_article(
        "https://www.ipos.gov.sg/news/x/", mock_client(_page("ipos_article.html"))
    )
    assert art["title"] == "Singapore’s strong innovation foundations recognised globally"
    assert art["published_date"] == "2026-09-29"
    assert len(art["content_text"]) > 2000


def test_judiciary_article_parsing(mock_client) -> None:
    text = judiciary.fetch_article_content(
        "https://www.judiciary.gov.sg/x", mock_client(_page("judiciary_article.html"))
    )
    assert text.startswith("POLARIS 2026 Appreciation keynote")
    assert "The Honourable Justice Goh Yihan" in text
    assert len(text) > 5000


def test_judiciary_article_with_div_only_body(mock_client) -> None:
    # Media advisories put the body in bare <div>s; the p/li/td pass found nothing
    # and stored empty content_text in production.
    text = judiciary.fetch_article_content(
        "https://www.judiciary.gov.sg/x", mock_client(_page("judiciary_article_divs.html"))
    )
    paras = text.split("\n\n")
    assert len(paras) == 4
    assert paras[0].startswith("1.")
    assert "special sitting of the Criminal Mentions Court" in paras[0]
    assert paras[-1].startswith("4.")
    assert "Topics" not in text and "Court proceedings" not in text


def test_judiciary_listing_parsing(mock_client) -> None:
    client = mock_client(
        lambda r: httpx.Response(200, content=read_fixture_bytes("judiciary_list.json"))
    )
    items = judiciary.fetch_listing_page(client, 0, "2026")
    assert [i["published_date"] for i in items] == ["2026-11-06", "2026-11-04", "2026-11-04"]
    assert items[0]["content_type"] == "Speech"
    assert items[0]["courts"] == "Supreme Court|Singapore International Commercial Court"
    assert items[2]["content_type"] == "Media Release"
    assert items[1]["title"] == "Justice Goh Yihan: Keynote address at POLARIS 2026"
    assert all(i["source_url"].startswith("https://www.judiciary.gov.sg/") for i in items)


def test_judiciary_listing_request_shape(mock_client) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"listPartialView": ""})

    assert judiciary.fetch_listing_page(mock_client(handler), 2, "2026") == []
    req = seen[0]
    assert req.method == "POST"
    body = json.loads(req.content)["model"]
    assert body["CurrentPage"] == 2 and body["SelectedYear"] == "2026"
    assert req.headers["content-type"].startswith("application/json")


PRESS_URL = (
    "https://www.mlaw.gov.sg/newsroom/news/sms-murali-pillai-speaks-on-singapore-india-"
    "legal-ties-and-the-rule-of-law-at-siac-annual-india-conference-2026"
)


def test_mlaw_rss_discovery(mock_client) -> None:
    client = mock_client(lambda r: httpx.Response(200, content=read_fixture_bytes("mlaw_rss.xml")))
    items = mlaw.discover_news_from_feed(client, set())
    # 6 items in the fixture; the 2025-10-24 one is dropped by START_DATE
    assert len(items) == 5
    by_url = {i["source_url"]: i for i in items}
    assert by_url[PRESS_URL]["published_date"] == "2026-11-30"
    assert by_url[PRESS_URL]["category"] == "press-releases"
    assert (
        by_url[
            "https://www.mlaw.gov.sg/newsroom/news/oral-answer-by-senior-minister-of-state-"
            "murali-pillai-on-shell-companies-and-rental-liabilities"
        ]["category"]
        == "replies"
    )
    assert (
        by_url[
            "https://www.mlaw.gov.sg/newsroom/news/public-consultation-on-artificial-"
            "intelligence-and-singapore-s-intellectual-property-regime"
        ]["category"]
        == "public-consultations"
    )
    assert all(i["title"] for i in items)
    assert not any(i["source_url"].endswith("icdrc-conference-2025") for i in items)


def test_mlaw_discovery_dedups_across_url_formats(mock_client) -> None:
    """The Nov 2026 site refresh moved articles from root-level /<slug>/ to
    /newsroom/news/<slug>/; slug-level dedup must not re-import an article
    already stored under its old URL."""
    client = mock_client(lambda r: httpx.Response(200, content=read_fixture_bytes("mlaw_rss.xml")))
    existing = {
        "https://www.mlaw.gov.sg/sms-murali-pillai-speaks-on-singapore-india-legal-ties-"
        "and-the-rule-of-law-at-siac-annual-india-conference-2026/"
    }
    items = mlaw.discover_news_from_feed(client, existing)
    assert PRESS_URL not in {i["source_url"] for i in items}
    assert len(items) == 4


def test_mlaw_url_slug() -> None:
    assert (
        mlaw.url_slug("https://www.mlaw.gov.sg/some-old-slug/")
        == mlaw.url_slug("https://www.mlaw.gov.sg/newsroom/news/some-old-slug")
        == "some-old-slug"
    )


def test_mlaw_metadata_line_filter() -> None:
    assert mlaw._is_metadata_line("4 November 2026Posted inSpeeches")
    assert mlaw._is_metadata_line("4 November 2026 Posted in Press Releases")
    assert mlaw._is_metadata_line("Posted in Speeches")
    assert mlaw._is_metadata_line("Last updated on 3 November 2026")
    # standalone byline dates rendered by the Isomer template near the title
    assert mlaw._is_metadata_line("30 November 2026")
    assert mlaw._is_metadata_line("30 NOVEMBER 2026")
    assert not mlaw._is_metadata_line("The Ministry has posted information in its annual report.")


def test_mlaw_fetch_article_page(mock_client) -> None:
    # Pre-refresh page shape; still shipped, still parsed.
    art = mlaw.fetch_article("https://www.mlaw.gov.sg/x/", mock_client(_page("mlaw_article.html")))
    assert art["title"].startswith("Speech by Senior Parliamentary Secretary")
    assert art["published_date"] == "2026-11-04"
    assert "Posted in" not in art["content_text"]


def test_mlaw_fetch_article_newsite_page(mock_client) -> None:
    # Real (trimmed) page from the Isomer-based site live since Nov 2026.
    art = mlaw.fetch_article(
        "https://www.mlaw.gov.sg/newsroom/news/x", mock_client(_page("mlaw_newsite_article.html"))
    )
    assert art["title"].startswith("Senior Minister of State Murali Pillai SC")
    assert art["published_date"] == "2026-11-30"
    ct = art["content_text"]
    # body text, not chrome: numbered press-release paragraphs, no repeated
    # headline, no standalone byline date, no gov.sg banner
    assert ct.startswith("1.")
    assert "30 November 2026" not in ct
    assert "30 NOVEMBER 2026" not in ct
    assert "Singapore Government Agency Website" not in ct
    assert "go.gov.sg/smsmumbai" in ct


def test_agc_sitemap_discovery(mock_client) -> None:
    client = mock_client(
        lambda r: httpx.Response(200, content=read_fixture_bytes("agc_sitemap.xml"))
    )
    urls = agc.discover_urls_from_sitemap(client, set())
    assert len(urls) == 4  # index page and non-newsroom urls excluded
    assert all("/newsroom/" in u and not u.endswith("/newsroom/") for u in urls)
    assert agc.discover_urls_from_sitemap(client, {urls[0]}) == urls[1:]


@pytest.mark.parametrize(
    "url,title,expected",
    [
        ("https://x/newsroom/agc-media-statement-foo/", "t", "media-statement"),
        ("https://x/newsroom/agc-press-release-foo/", "t", "press-release"),
        ("https://x/newsroom/foo/", "Speech by AG", "speech"),
        ("https://x/newsroom/foo/", "Reappointment of Judge", "appointment"),
        ("https://x/newsroom/foo-pleads-guilty/", "t", "prosecution"),
        ("https://x/newsroom/foo/", "Something else", "other"),
    ],
)
def test_agc_infer_category(url: str, title: str, expected: str) -> None:
    assert agc.infer_category(url, title) == expected


@pytest.mark.parametrize("name", ALL_NEWS_MODULES)
def test_make_id_is_sha256_prefix(name: str) -> None:
    mod = load_module(name)
    url = "https://www.example.gov.sg/news/a"
    assert mod.make_id(url) == hashlib.sha256(url.encode()).hexdigest()[:12]


@pytest.mark.parametrize("name", ALL_NEWS_MODULES)
def test_parse_date_string(name: str) -> None:
    mod = load_module(name)
    assert mod.parse_date_string("8 April 2026") == "2026-04-08"
    assert mod.parse_date_string("08 Apr 2026") == "2026-04-08"
    if name != "judiciary_news":  # judiciary only parses the bare listing format
        assert mod.parse_date_string("Published on 3 March 2026.") == "2026-03-03"
    assert mod.parse_date_string("not a date") is None
