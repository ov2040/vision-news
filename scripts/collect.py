"""جمع الأخبار من المصادر وتصنيفها بالقواعد.

لكل مصدر: RSS مباشر، ثم صفحات المصدر، ثم Google News كبديل أخير.
يحتفظ فقط بالأخبار المرتبطة بالرؤية (relevant) أو المحتملة (uncertain)،
ويسجّل كل رابط رآه في data/state/seen.json حتى لا يُعالَج مرتين.
لا يُحفظ نص الخبر الكامل: العنوان ومقتطف قصير ورابط المصدر فقط.

التشغيل:  python scripts/collect.py [--source ID] [--no-body]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import feedparser
import requests
from bs4 import BeautifulSoup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # لمصادر verifySSL=false فقط

from common import (CONFIG, STATE, article_id, classification_fields, clean_text, legislation_boost, load_articles, now_iso,
                    read_json, save_articles, title_key, url_key, write_json)
from taxonomy.classify import classify

UA = "Mozilla/5.0 (compatible; VisionNewsMonitor/1.0; +https://github.com/)"
TIMEOUT = 15
SEEN_DAYS = 90            # مدة تذكّر الروابط التي رُئيت
EXCLUDED_DAYS = 14        # مدة حفظ سجل المستبعد للمراجعة
MAX_ITEMS_PER_SOURCE = 120
MAX_BODY_FETCHES = 60     # حد قراءة صفحات الأخبار في التشغيلة الواحدة
EXCERPT_CHARS = 400
MAX_AGE_DAYS = 14         # يُتجاهل ما نُشر قبل ذلك (Google News يعيد أخبارًا قديمة جدًا)

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "ar,en;q=0.8"})


def get(url: str, verify: bool = True) -> requests.Response:
    last = None
    for attempt in range(2):
        try:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=True, verify=verify)
            if r.status_code >= 500 and attempt == 0:
                time.sleep(3)
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:  # إعادة محاولة واحدة لأخطاء الشبكة المؤقتة
            last = e
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code is not None and code < 500:
                raise
            if attempt == 0:
                time.sleep(3)
    raise last if last else RuntimeError("fetch failed")


def parse_date(entry) -> str | None:
    for k in ("published_parsed", "updated_parsed"):
        t = entry.get(k)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc).isoformat()
            except (TypeError, ValueError):
                pass
    return None


def http_url(value: str) -> bool:
    try:
        u = urlsplit(value)
        return u.scheme in ("http", "https") and bool(u.hostname) and not u.username
    except (ValueError, TypeError):
        return False


def google_url(value: str) -> bool:
    try:
        return urlsplit(value).hostname == "news.google.com"
    except (ValueError, TypeError):
        return False


def normalized_date(value: str | None) -> str | None:
    """تاريخ ISO منشور؛ لا نخترع تاريخًا عندما لا يقدمه المصدر."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=4)))
        dt = dt.astimezone(timezone.utc)
        if dt > datetime.now(timezone.utc) + timedelta(days=1):
            return None
        return dt.isoformat(timespec="seconds")
    except (ValueError, TypeError, AttributeError):
        return None


def path_date(url: str) -> str | None:
    m = re.match(r"^/(\d{4})/(\d{2})/(\d{2})/", urlsplit(url).path)
    return normalized_date("-".join(m.groups())) if m else None


def shabiba_date(soup) -> str | None:
    """تاريخ النشر العربي الظاهر بجوار رمز الساعة في صفحة الخبر بالشبيبة."""
    months = "يناير فبراير مارس أبريل مايو يونيو يوليو أغسطس سبتمبر أكتوبر نوفمبر ديسمبر".split()
    for icon in soup.select("span.text-muted i.fa-clock-o"):
        value = icon.parent.get_text(" ", strip=True).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
        m = re.search(r"(\d{1,2})\s*/\s*([\u0600-\u06ff]+)\s*/\s*(\d{4})\s+(\d{1,2}):(\d{2})\s*([صم]?)", value)
        if not m or m[2] not in months:
            continue
        day, month, year, hour, minute = int(m[1]), months.index(m[2]) + 1, int(m[3]), int(m[4]), int(m[5])
        if m[6] == "م" and 1 <= hour < 12:
            hour += 12
        if m[6] == "ص" and hour == 12:
            hour = 0
        return normalized_date(f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:00+04:00")
    return None


def page_date(soup) -> str | None:
    for name in ("article:published_time", "datePublished", "pubdate", "date"):
        node = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name}) or soup.find("meta", attrs={"itemprop": name})
        if node and (dt := normalized_date(node.get("content"))):
            return dt
    def article_date(obj):
        if isinstance(obj, dict):
            types = obj.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if any(t in ("NewsArticle", "Article", "BlogPosting", "ReportageNewsArticle") for t in types or []):
                if dt := normalized_date(obj.get("datePublished")):
                    return dt
            return article_date(obj.get("@graph"))
        if isinstance(obj, list):
            return next((dt for x in obj if (dt := article_date(x))), None)
        return None
    for node in soup.find_all("script", type="application/ld+json"):
        try:
            if dt := article_date(json.loads(node.get_text())):
                return dt
        except (ValueError, TypeError):
            pass
    for node in soup.select("time[itemprop=datePublished][datetime], article time[datetime]"):
        if dt := normalized_date(node.get("datetime")):
            return dt
    return None


def from_feed(url: str, source: dict) -> list[dict]:
    via_google = google_url(url)
    r = get(url, True if via_google else source.get("verifySSL", True))
    feed = feedparser.parse(r.content)
    if feed.bozo and not feed.entries:
        raise RuntimeError(f"ملف RSS غير صالح: {type(feed.bozo_exception).__name__}")
    items = []
    for e in feed.entries[:MAX_ITEMS_PER_SOURCE]:
        title = clean_text(e.get("title", ""))
        link = e.get("link", "")
        if not link:
            continue
        link = urljoin(url, link)
        if not title or not http_url(link):
            continue
        source_name = None
        if source.get("aggregator") or via_google:
            # عناوين Google News تنتهي بـ " - اسم المصدر"
            src = e.get("source", {})
            source_name = (src.get("title") if isinstance(src, dict) else None)
            m = re.match(r"^(.*)\s+-\s+([^-]{2,60})$", title)
            if m:
                title, source_name = m.group(1).strip(), source_name or m.group(2).strip()
        summary = clean_text(e.get("summary", "") or e.get("description", ""))
        items.append({"title": title, "url": link, "summary": summary, "publishedAt": normalized_date(parse_date(e)) or path_date(link),
                      "publisher": source_name})
    return items


def from_page(url: str, pattern: str, verify: bool = True) -> list[dict]:
    r = get(url, verify)
    # لا نعتمد ترميز HTTP الافتراضي Latin-1 عند قراءة الصحف العربية.
    soup = BeautifulSoup(r.content, "html.parser")
    rx = re.compile(pattern) if pattern else None
    host = (urlsplit(r.url).hostname or "").removeprefix("www.")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(r.url, a["href"])
        heading = a.find(["h1", "h2", "h3", "h4", "h5", "h6"])
        image = a.find("img", alt=True)
        text = clean_text(heading.get_text(" ") if heading else a.get("title") or a.get("aria-label") or (image.get("alt") if image else "") or a.get_text(" "))
        # بعض الصفحات تضع «منذ ٣ ساعات» داخل رابط العنوان.
        text = re.sub(r"\s+منذ\s+.*$", "", text).strip()
        if not http_url(href) or (urlsplit(href).hostname or "").removeprefix("www.") != host:
            continue
        if len(text) < 12 or href in seen or not rx or not rx.search(href):
            continue
        seen.add(href)
        time_node = a.find("time", datetime=True)
        dt = normalized_date(time_node.get("datetime")) if time_node else None
        items.append({"title": text, "url": href, "summary": "", "publishedAt": dt or path_date(href), "publisher": None})
        if len(items) >= MAX_ITEMS_PER_SOURCE:
            break
    return items


def fetch_article(url: str) -> tuple[str, str | None]:
    """نص الخبر لتحسين التصنيف وتاريخ النشر؛ لا يُحفظ النص الكامل."""
    try:
        r = get(url)
    except Exception:
        return "", None
    soup = BeautifulSoup(r.content, "html.parser")
    dt = page_date(soup)
    if not dt and (urlsplit(url).hostname or "").removeprefix("www.") == "shabiba.com":
        dt = shabiba_date(soup)
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()
    paras = [clean_text(p.get_text(" ")) for p in soup.find_all("p")]
    return "\n".join(p for p in paras if len(p) > 40)[:6000], dt


def fetch_body(url: str) -> str:
    return fetch_article(url)[0]


def load_sources(only: str | None) -> list[dict]:
    cfg = read_json(CONFIG / "sources.json", {"sources": []})
    return [s for s in cfg["sources"] if s.get("active", True) and (not only or s["id"] == only)]


def collect_source(source: dict) -> tuple[list[dict], dict]:
    status = {"method": None, "route": None, "url": None, "pageUrls": [], "errors": [], "latestPublishedAt": None, "undated": 0, "stale": False}
    feeds = source.get("feeds", [])
    candidates = ([(u, "rss", "direct") for u in feeds if not google_url(u)]
                  + [(u, "page", "direct") for u in source.get("pages", [])]
                  + [(u, "rss", "aggregator" if source.get("aggregator") else "fallback") for u in feeds if google_url(u)])
    stale_candidate = None
    page_items, page_urls = {}, []
    def combined_pages():
        items = list(page_items.values())[:MAX_ITEMS_PER_SOURCE]
        status.update(method="page", route="direct", url=page_urls[0], pageUrls=page_urls,
                      latestPublishedAt=max((x["publishedAt"] for x in items if x.get("publishedAt")), default=None),
                      undated=sum(not x.get("publishedAt") for x in items))
        return items, status
    for url, method, route in candidates:
        if route != "direct" and page_items:
            return combined_pages()
        try:
            items = (from_feed(url, source) if method == "rss" else
                     from_page(url, source.get("linkPattern", ""), source.get("verifySSL", True)))
            if items:
                latest = max((x["publishedAt"] for x in items if x.get("publishedAt")), default=None)
                undated = sum(not x.get("publishedAt") for x in items)
                limit = {"daily": 3, "weekly": 10, "irregular": 30}.get(source.get("publishes"), 14)
                stale = bool(latest and not undated and latest < (datetime.now(timezone.utc) - timedelta(days=limit)).isoformat())
                details = dict(method=method, route=route, url=url, latestPublishedAt=latest, undated=undated, stale=stale)
                if stale:
                    status["errors"].append(f"{url}: أحدث مادة قديمة ({latest[:10]})")
                    if stale_candidate is None or latest > stale_candidate[1]["latestPublishedAt"]:
                        stale_candidate = (items, details)
                    continue
                if method == "page":
                    page_urls.append(url)
                    for item in items:
                        page_items.setdefault(url_key(item["url"]), item)
                    if len(page_items) >= MAX_ITEMS_PER_SOURCE:
                        return combined_pages()
                    continue
                status.update(details)
                return items, status
            status["errors"].append(f"{url}: لا عناصر صالحة")
        except Exception as e:
            status["errors"].append(f"{url}: {short_error(e)}")
    if page_items:
        return combined_pages()
    if stale_candidate:
        items, details = stale_candidate
        status.update(details)
        return items, status
    return [], status


def short_error(e: Exception) -> str:
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    return f"{type(e).__name__}: {str(e)[:120]}"


def prune(seen: dict, excluded: list) -> tuple[dict, list]:
    cut_seen = (datetime.now(timezone.utc) - timedelta(days=SEEN_DAYS)).isoformat()
    cut_ex = (datetime.now(timezone.utc) - timedelta(days=EXCLUDED_DAYS)).isoformat()
    return ({k: v for k, v in seen.items() if v.get("t", "") >= cut_seen},
            [x for x in excluded if x.get("t", "") >= cut_ex])


def run(only: str | None = None, fetch_bodies: bool = True) -> dict:
    t0 = now_iso()
    seen = read_json(STATE / "seen.json", {})
    excluded = read_json(STATE / "excluded_recent.json", [])
    health = read_json(STATE / "sources_status.json", {})
    articles = load_articles()
    titles = {a.get("titleKey"): a for a in articles.values()}
    archived_urls = {url_key(a["url"]) for a in articles.values()}
    sources = load_sources(only)
    if not sources:
        raise ValueError("المصدر غير موجود أو موقوف")
    body_budget = MAX_BODY_FETCHES
    totals = {"found": 0, "new": 0, "kept": 0, "excluded": 0, "duplicates": 0,
              "sources": len(sources), "direct": 0, "fallback": 0, "aggregator": 0, "failed": 0, "stale": 0}

    for index, source in enumerate(sources):
        sid = source["id"]
        h = health.get(sid, {"consecutiveFailures": 0})
        items, st = collect_source(source)
        h.update(lastRunAt=t0, **{k: st[k] for k in ("method", "route", "url", "pageUrls", "latestPublishedAt", "undated", "stale")},
                 errors=st["errors"][:12], found=len(items), new=0, kept=0)
        if not items:
            h["consecutiveFailures"] = h.get("consecutiveFailures", 0) + 1
            totals["failed"] += 1
            health[sid] = h
            print(f"✗ {sid}: فشل ({'; '.join(st['errors'][:3])})")
            continue
        h["consecutiveFailures"] = 0
        if st["stale"]:
            totals["stale"] += 1
        else:
            h["lastSuccessAt"] = t0
            if st["route"] == "direct":
                h["lastDirectSuccessAt"] = t0
        totals[st["route"]] += 1
        # حصة مرنة لكل مصدر حتى لا تستهلك المصادر الأولى ميزانية قراءة المتون.
        source_budget = body_budget // (len(sources) - index)
        new = kept = 0
        for it in items:
            key = url_key(it["url"])
            if key in archived_urls or key in seen:
                continue
            new += 1
            if it["publishedAt"] and it["publishedAt"] < (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).isoformat():
                seen[key] = {"v": "too_old", "t": t0}
                continue
            tk = title_key(it["title"])
            if tk in titles:
                old = titles[tk]
                # تحسين رابط الخبر نفسه عند العثور عليه مباشرةً، دون تغيير معرّفه أو قرار المراجعة.
                if old["source"] == sid and google_url(old["url"]) and st["route"] == "direct" and not google_url(it["url"]):
                    old.setdefault("discoveryUrl", old["url"])
                    old["url"] = it["url"]
                    old["transport"] = "direct"
                    archived_urls.add(key)
                seen[key] = {"v": "duplicate", "t": t0}
                totals["duplicates"] += 1
                continue
            omani = bool(source.get("omaniOutlet"))
            res = classify(it["title"], it["summary"], omani)
            if res.outcome in ("relevant", "uncertain") and fetch_bodies and source_budget > 0 and not google_url(it["url"]):
                body_budget -= 1
                source_budget -= 1
                if not it["publishedAt"]:
                    body, dt = fetch_article(it["url"])
                    it["publishedAt"] = dt
                    if dt and dt < (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).isoformat():
                        seen[key] = {"v": "too_old", "t": t0}
                        continue
                else:
                    body = fetch_body(it["url"])
                if body:
                    res = classify(it["title"], f"{it['summary']}\n{body}", omani)
            res = legislation_boost(res, it["title"], it["summary"])
            if res.outcome not in ("relevant", "uncertain"):
                seen[key] = {"v": res.outcome, "t": t0}
                excluded.append({"t": t0, "source": sid, "title": it["title"][:200], "url": it["url"], "why": res.outcome})
                totals["excluded"] += 1
                continue
            aid = article_id(key)
            articles[aid] = {
                "id": aid, "url": it["url"], "title": it["title"], "titleKey": tk,
                "excerpt": it["summary"][:EXCERPT_CHARS],
                "source": sid, "publisher": it.get("publisher"), "lang": source.get("lang", "ar"),
                "publishedAt": it["publishedAt"], "collectedAt": t0,
                "transport": st["route"],
                **classification_fields(res),
            }
            titles[tk] = articles[aid]
            archived_urls.add(key)
            seen[key] = {"v": res.outcome, "t": t0}
            kept += 1
        h["new"] = new
        h["kept"] = kept
        h["undated"] = sum(not it.get("publishedAt") for it in items)
        h["latestPublishedAt"] = max((it["publishedAt"] for it in items if it.get("publishedAt")), default=None)
        if kept:
            h["lastNewArticleAt"] = t0
        health[sid] = h
        totals["found"] += len(items)
        totals["new"] += new
        totals["kept"] += kept
        print(f"✓ {sid}: {len(items)} عنصر، {new} جديد، {kept} مرتبط بالرؤية ({st['method']})")

    seen, excluded = prune(seen, excluded)
    save_articles(articles)
    write_json(STATE / "seen.json", seen, indent=None)
    write_json(STATE / "excluded_recent.json", excluded)
    write_json(STATE / "sources_status.json", health)
    runs = read_json(STATE / "runs.json", [])
    # الاختبار الفردي لا يوهم الواجهة بأن جميع المصادر تحدّثت.
    if only is None:
        runs.append({"at": t0, **totals})
        write_json(STATE / "runs.json", runs[-200:])
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"\n## حالة تدفق الأخبار\n- مباشر: {totals['direct']}؛ بديل: {totals['fallback']}؛ تجميع: {totals['aggregator']}؛ فشل: {totals['failed']}؛ قديم: {totals['stale']}\n")
            for source in sources:
                h = health[source["id"]]
                f.write(f"- {source['nameAr']}: {h.get('route') or 'فشل'} — {h['found']} مرشح، {h['kept']} محفوظ\n")
    print(f"المجموع: {totals}")
    return totals


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--source")
    ap.add_argument("--no-body", action="store_true")
    ap.add_argument("--probe", action="store_true", help="فحص الربط فقط دون تغيير الأرشيف أو سجلات الحالة")
    a = ap.parse_args()
    if a.probe:
        sources = load_sources(a.source)
        if not sources:
            ap.error("المصدر غير موجود أو موقوف")
        degraded = False
        for source in sources:
            items, st = collect_source(source)
            degraded = degraded or not items or st["stale"]
            print(json.dumps({"id": source["id"], "found": len(items), **st}, ensure_ascii=False), flush=True)
        sys.exit(1 if degraded else 0)
    run(a.source, not a.no_body)
    sys.exit(0)
