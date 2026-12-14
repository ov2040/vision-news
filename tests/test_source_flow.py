"""اختبارات موثوقية مصادر الأخبار دون اتصالات خارجية."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
import collect
import common

GOOGLE = "https://news.google.com/rss/search?q=site:example.om"
DIRECT = "https://example.om/rss"
PAGE = "https://example.om/"
PAGE2 = "https://example.om/local"


def item(title="خبر عُماني عن الطاقة المتجددة", url="https://example.om/article/1", date=None):
    return {"title": title, "url": url, "summary": "", "publishedAt": date, "publisher": None}


def source(**kw):
    return dict(id="ex", nameAr="مصدر", omaniOutlet=True, publishes="daily", lang="ar",
                feeds=[GOOGLE, DIRECT], pages=[PAGE, PAGE2], linkPattern=r"example\.om/article/\d+", **kw)


def test_direct_before_google_even_when_configured_first(monkeypatch):
    calls = []
    def feed(u, s):
        calls.append(u)
        if u == DIRECT:
            raise RuntimeError("broken RSS")
        return [item(url="https://news.google.com/rss/articles/1")]
    def page(u, *args):
        calls.append(u)
        return [item(url="https://example.om/article/1"),
                item(url="https://example.om/article/" + ("2" if u == PAGE else "3"))]
    monkeypatch.setattr(collect, "from_feed", feed)
    monkeypatch.setattr(collect, "from_page", page)
    items, st = collect.collect_source(source())
    assert calls == [DIRECT, PAGE, PAGE2]
    assert len(items) == 3 and st["route"] == "direct" and st["method"] == "page"
    assert st["pageUrls"] == [PAGE, PAGE2] and st["errors"]


def test_fallback_and_stale_feed(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(collect, "from_feed", lambda u, s: [item(date=recent if u == GOOGLE else old)])
    monkeypatch.setattr(collect, "from_page", lambda *a: [])
    items, st = collect.collect_source(source())
    assert st["route"] == "fallback" and not st["stale"] and items[0]["publishedAt"] == recent
    assert any("قديمة" in e for e in st["errors"])
    monkeypatch.setattr(collect, "from_feed", lambda u, s: [item(date=old)])
    items, st = collect.collect_source(source())
    assert st["stale"] and st["route"] == "direct" and items


def test_aggregate_is_not_direct(monkeypatch):
    monkeypatch.setattr(collect, "from_feed", lambda *a: [item()])
    s = source(aggregator=True)
    s["feeds"], s["pages"] = [GOOGLE], []
    assert collect.collect_source(s)[1]["route"] == "aggregator"


def test_changed_url_patterns_and_arabic_encoding(monkeypatch):
    cfg = {s["id"]: s for s in json.loads((ROOT / "config" / "sources.json").read_text())["sources"]}
    arabic = "تدشين مشروع تنموي"
    class Resp:
        def __init__(self, url, html):
            self.url, self.content = url, html.encode("utf-8")
    html = f'<html><meta charset="utf-8"><a href="/article/50434/x">{arabic}<span> منذ ٣ ساعات</span></a><a href="https://other.om/?x=alwatan.om/article/123">{arabic}</a><a href="/local">المحليات</a></html>'
    monkeypatch.setattr(collect, "get", lambda *a: Resp("https://alwatan.om/", html))
    items = collect.from_page("https://alwatan.om/", cfg["alwatan"]["linkPattern"])
    assert len(items) == 1 and items[0]["title"] == arabic and items[0]["publishedAt"] is None
    dt = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat().replace("-", "/")
    html = f'<html><meta charset="utf-8"><a href="/{dt}/104827"><img alt="{arabic}"></a></html>'
    monkeypatch.setattr(collect, "get", lambda *a: Resp("https://www.atheer.om/", html))
    items = collect.from_page("https://www.atheer.om/", cfg["atheer"]["linkPattern"])
    assert len(items) == 1 and items[0]["title"] == arabic and items[0]["publishedAt"]


def test_article_date_from_publication_metadata():
    html = '<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle","datePublished":"2026-12-05T12:00:00+04:00"}]}</script>'
    assert collect.page_date(collect.BeautifulSoup(html, "html.parser")) == "2026-12-05T08:00:00+00:00"
    assert collect.normalized_date("not a date") is None
    assert collect.path_date("https://www.atheer.om/2026/11/01/1234") == "2026-10-31T20:00:00+00:00"


def test_failure_does_not_retry_permanent_errors(monkeypatch):
    import requests
    called = []
    def get(*args, **kw):
        called.append(args[0])
        rsp = requests.Response()
        rsp.status_code = 404
        rsp.url = args[0]
        return rsp
    monkeypatch.setattr(collect.session, "get", get)
    import pytest
    with pytest.raises(requests.HTTPError):
        collect.get(DIRECT)
    assert len(called) == 1


def test_failure_health_and_archive_id_preservation(tmp_path, monkeypatch):
    state, root = tmp_path / "state", tmp_path / "articles"
    monkeypatch.setattr(collect, "STATE", state)
    monkeypatch.setattr(common, "ARTICLES", root)
    s = source()
    monkeypatch.setattr(collect, "load_sources", lambda only: [s])
    today = common.now_iso()
    title = "سلطنة عُمان توقع اتفاقيتين لمشروعات الهيدروجين الأخضر بالدقم"
    previous = {"id": "oldid", "url": "https://news.google.com/rss/articles/old", "title": title,
                "titleKey": common.title_key(title), "source": "ex", "publishedAt": today,
                "collectedAt": today, "status": "confirmed"}
    common.save_articles({"oldid": previous})
    common.write_json(state / "sources_status.json", {"ex": {"found": 100, "new": 20, "kept": 10}})
    common.write_json(state / "runs.json", [{"at": "previous"}])
    monkeypatch.setattr(collect, "from_feed", lambda *a: [])
    monkeypatch.setattr(collect, "from_page", lambda *a: [])
    assert collect.run(only="ex", fetch_bodies=False)["failed"] == 1
    health = common.read_json(state / "sources_status.json", {})["ex"]
    assert health["kept"] == health["found"] == health["new"] == 0
    assert common.read_json(state / "runs.json", [])[0]["at"] == "previous"
    assert "oldid" in common.load_articles()
    link = "https://example.om/article/1"
    monkeypatch.setattr(collect, "from_feed", lambda *a: [item(title, link, today)])
    t = collect.run(fetch_bodies=False)
    assert t["direct"] == 1 and t["duplicates"] == 1
    upgraded = common.load_articles()["oldid"]
    assert upgraded["url"] == link and upgraded["status"] == "confirmed" and upgraded["discoveryUrl"] == previous["url"]
    assert len(common.load_articles()) == 1


def test_bad_links_rejected_and_google_tls_verified(monkeypatch):
    xml = '''<rss version="2.0"><channel><item><title>خبر تجريبي</title><link></link></item>
     <item><title>رابط سيئ</title><link>javascript:alert(1)</link></item>
     <item><title>خبر صالح</title><link>https://example.om/article/1</link></item></channel></rss>'''
    checked = []
    class R:
        content = xml.encode()
    monkeypatch.setattr(collect, "get", lambda u, verify: checked.append(verify) or R())
    items = collect.from_feed(GOOGLE, {"verifySSL": False})
    assert checked == [True] and len(items) == 1 and items[0]["url"].endswith("/article/1")


def test_shabiba_date_uses_article_clock_and_arabic_numerals():
    html = '<span class="text-muted"><i class="fa fa-clock-o ml-1"></i>الأحد ١٣/ديسمبر/٢٠٢٦ ١٧:٠٣ م</span>'
    assert collect.shabiba_date(collect.BeautifulSoup(html, "html.parser")) == "2026-12-13T13:03:00+00:00"
