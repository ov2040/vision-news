"""النشرة الأسبوعية بالبريد لمختصي الأولويات.

الوضعان:
  python scripts/newsletter.py preview   نسخة معاينة لك أنت فقط (تحوي كل الأولويات)
  python scripts/newsletter.py send      إرسال لكل مختص نشرة أولوياته (بعد مراجعتك للمعاينة)

الفترة: الأسبوع (الأحد–السبت) الذي ينتهي قبل يوم التشغيل أو فيه. يمكن تحديده: --week 2026-11-08

الإعداد كله في أسرار GitHub (لا يُكتب أي بريد في المستودع العام):
  SMTP_USER       عنوان Gmail المرسِل
  SMTP_PASSWORD   كلمة مرور التطبيقات (App Password) لهذا الحساب
  RECIPIENTS_KEY  كلمة سر القائمة البريدية المشفّرة data/recipients.enc (تُدار من صفحة «إدارة المنصة»)
  RECIPIENTS      (بديل اختياري) سطر لكل مستلم:  البريد, رموز الأولويات أو ALL
                  مثال:  ahmed@economy.gov.om, P06 P08
  PREVIEW_TO      (اختياري) بريد المعاينة؛ الافتراضي SMTP_USER

قواعد الأمان: لا صور ولا مرفقات ولا تتبع؛ الروابط مباشرة لمواقع الصحف فقط (روابط Google الوسيطة تُحذف ويبقى اسم المصدر)؛
كل مستلم يُرسل له منفردًا فلا تنكشف عناوين الآخرين.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import smtplib
import ssl
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from urllib.parse import urlsplit

from build import week_start
from common import SITE, STATE, now_iso, read_json, write_json

MUSCAT = timezone(timedelta(hours=4))
SITE_URL = os.getenv("SITE_URL", "https://ov2040.github.io/vision-news/")
TYPE_ORDER = ["decree", "decision", "international", "agreement", "figures", "project", "other", "event"]
MAX_PER_PRIORITY = 8
e = html.escape


# ---------------------------------------------------------------- البيانات
def load(week: str | None):
    meta = read_json(SITE / "data" / "meta.json", None)
    if not meta:
        raise SystemExit("لم تُبنَ البيانات: شغّل scripts/build.py أولًا.")
    today = datetime.now(MUSCAT).date()
    start = date.fromisoformat(week) if week else week_start(today - timedelta(days=1))
    rid = f"w-{start.isoformat()}"
    report = read_json(SITE / "data" / "reports" / f"{rid}.json", None)
    if not report:
        raise SystemExit(f"لا يوجد تقرير للأسبوع {start} (لا أخبار فيه).")
    arts = read_json(SITE / "data" / "articles.json", [])
    arts = [a for a in arts if a["st"] in ("auto", "confirmed") and report["start"] <= a["d"] <= report["end"]]
    return meta, report, arts


def parse_recipients(raw: str, valid: set) -> tuple[list, list]:
    out, errors = [], []
    for n, line in enumerate((raw or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        email, _, codes = line.partition(",")
        email = email.strip()
        if "@" not in email:
            errors.append(f"سطر {n}: بريد غير صالح")
            continue
        codes = [c.strip().upper() for c in codes.replace("،", " ").replace(";", " ").split() if c.strip()] or ["ALL"]
        bad = [c for c in codes if c != "ALL" and c not in valid]
        if bad:
            errors.append(f"سطر {n}: رموز غير معروفة {bad}")
            continue
        out.append({"email": email, "codes": codes})
    return out, errors


# ---------------------------------------------------------------- الصياغة
# تصميم البريد: عمود واحد بعرض 600، كل الكتل محاذاة يمين، الخبر الواحد يظهر مرة واحدة
# (يُجمع الخبر نفسه من عدة صحف/لغتين في سطر واحد مع «+N مصادر»، ولا يتكرر بين الأولويات).
PURPLE, INK, MUTED, LINE, SOFT = "#3f3566", "#1f1d2b", "#7a7790", "#ebe9f2", "#f6f5fa"
MAX_EVENTS = 5


def src_name(a: dict, meta: dict) -> str:
    return a.get("pub") or next((s["nameAr"] for s in meta["sources"] if s["id"] == a["s"]), a["s"])


def ar_date(d: str) -> str:
    months = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
    try:
        x = date.fromisoformat(d)
        return f"{x.day} {months[x.month - 1]}"
    except Exception:
        return d


def title_html(a: dict) -> str:
    """العنوان العربي كما هو؛ الإنجليزي معزول الاتجاه حتى لا تنقلب علامات الترقيم، مع بقاء الحافة اليمنى موحدة."""
    t = e(a["t"])
    if a.get("lang") == "en":
        t = f'<span dir="ltr" style="unicode-bidi:isolate">{t}</span>'
    host = (urlsplit(a["u"]).hostname or "").removeprefix("www.")
    if host and "news.google." not in host:  # الروابط الوسيطة تُحذف ويبقى المصدر
        return f'<a href="{e(a["u"])}" style="color:{INK};text-decoration:none;font-weight:bold">{t}</a>'
    return f'<span style="color:{INK};font-weight:bold">{t}</span>'


def events(items: list) -> list[list]:
    """تجميع الأخبار المتطابقة ثم ترتيبها: المراسيم والقرارات أولًا، ثم الأكثر مصادر، ثم الأحدث."""
    from newstype import cluster
    groups = cluster(items)
    for g in groups:
        g.sort(key=lambda a: (a.get("lang") != "ar", TYPE_ORDER.index(a.get("ty", "other")) if a.get("ty", "other") in TYPE_ORDER else 9))
    # المراسيم والقرارات أولًا، ثم الأخبار العربية (فالنسخة الإنجليزية من الخبر نفسه تنزل تحتها)، ثم الأكثر مصادر، ثم النوع، ثم الأحدث
    rank = lambda g: (g[0].get("ty") not in ("decree", "decision"), g[0].get("lang") != "ar", -len({a["s"] for a in g}),
                      TYPE_ORDER.index(g[0].get("ty", "other")) if g[0].get("ty", "other") in TYPE_ORDER else 9,
                      "".join(chr(0x10FFFF - ord(c)) for c in max(a["d"] for a in g)))
    return sorted(groups, key=rank)


def event_row(g: list, meta: dict) -> str:
    lead = g[0]
    ty = meta["types"].get(lead.get("ty", "other"), {"icon": "•", "label": ""})
    others = len({a["s"] for a in g}) - 1
    extra = f' · <span style="color:{PURPLE}">+{others} {"مصدر" if others == 1 else "مصادر"}</span>' if others > 0 else ""
    return (f'<tr><td style="padding:10px 0;border-bottom:1px solid {LINE};text-align:right">'
            f'<div style="font-size:15px;line-height:1.65">{title_html(lead)}</div>'
            f'<div style="font-size:12px;color:{MUTED};margin-top:3px">{ty["icon"]} {e(ty["label"])} · {e(src_name(lead, meta))} · {ar_date(lead["d"])}{extra}</div>'
            f'</td></tr>')


def change_pill(n: int, prev: int) -> str:
    if prev == n:
        return f'<span style="color:{MUTED};font-size:12px">= كالأسبوع السابق</span>'
    up = n > prev
    color = "#1d7a4f" if up else "#b3412e"
    return f'<span style="color:{color};font-size:12px;white-space:nowrap">{"▲" if up else "▼"} {abs(n - prev)} عن الأسبوع السابق</span>'


def digest_html(dg: dict, by_id: dict, meta: dict) -> str:
    # تظهر فقط الخلاصة التحريرية (الذكاء الاصطناعي)؛ الخلاصة بالقواعد هي العناوين نفسها فلا تُكرر
    if not dg or not dg.get("bullets") or dg.get("source") != "ai":
        return ""
    rows = "".join(f'<li style="margin:0 0 6px">{e(b["text"])}</li>' for b in dg["bullets"][:5])
    return (f'<div style="background:{SOFT};border-right:3px solid {PURPLE};padding:10px 14px;margin:8px 0 4px;font-size:14px;line-height:1.7">'
            f'<div style="font-weight:bold;color:{PURPLE};margin-bottom:4px">الخلاصة</div><ul style="margin:0;padding:0 18px 0 0">{rows}</ul></div>')


def assign(arts: list, show: list[str]) -> dict[str, list]:
    """كل خبر في قسم واحد فقط: أول أولوية له من بين الأولويات المعروضة."""
    out = {c: [] for c in show}
    for a in arts:
        c = next((x for x in a["p"] if x in out), None)
        if c:
            out[c].append(a)
    return out


def section(code: str, items: list, meta: dict, report: dict, by_id: dict, cap: int, n_all: int | None = None) -> tuple[str, str, int]:
    pr = next(p for p in report["priorities"] if p["code"] == code)
    name, n = pr["nameAr"], (n_all if n_all is not None else len(items))
    head = (f'<tr><td style="padding:26px 0 6px;text-align:right">'
            f'<div style="font-size:17px;font-weight:bold;color:{PURPLE}">{e(name)}</div>'
            f'<div style="margin-top:3px"><span style="font-size:12px;color:{MUTED}">{code} · {n} خبر · </span>{change_pill(n, pr["prev"])}</div>'
            f'</td></tr>')
    if not items:
        return (head + f'<tr><td style="color:{MUTED};font-size:14px;padding:4px 0 0">لم تُرصد أخبار لهذه الأولوية هذا الأسبوع.</td></tr>',
                f"\n■ {name} ({code})\nلم تُرصد أخبار هذا الأسبوع.\n", 0)
    gs = events(items)
    rows = "".join(event_row(g, meta) for g in gs[:cap])
    more = (f'<tr><td style="padding:10px 0 0;font-size:13px;text-align:right"><a href="{SITE_URL}#/p/{code}?per={report["id"]}" '
            f'style="color:{PURPLE};font-weight:bold;text-decoration:none">كل أخبار الأولوية ({n}) ←</a></td></tr>') if n > min(cap, len(gs)) else ""
    dg = digest_html(pr.get("digest"), by_id, meta)
    html_ = head + (f'<tr><td>{dg}</td></tr>' if dg else "") + rows + more
    t = [f"\n■ {name} ({code}) — {n} خبر"]
    if dg:
        t += [f"• {b['text']}" for b in pr["digest"]["bullets"][:5]]
    t += [f"- {g[0]['t']} ({src_name(g[0], meta)}، {g[0]['d']})" + (f" +{len({a['s'] for a in g}) - 1} مصادر" if len(g) > 1 else "") for g in gs[:cap]]
    return html_, "\n".join(t) + "\n", n


def overview(show_n: list[tuple], report: dict) -> str:
    rows = "".join(
        f'<tr><td style="padding:6px 0;border-bottom:1px solid {LINE};font-size:13px;text-align:right">{e(name)}</td>'
        f'<td style="padding:6px 8px;border-bottom:1px solid {LINE};font-size:13px;text-align:center;font-weight:bold;width:44px">{n}</td>'
        f'<td style="padding:6px 0;border-bottom:1px solid {LINE};text-align:left;width:120px">{change_pill(n, prev)}</td></tr>'
        for name, n, prev in show_n)
    return (f'<tr><td style="padding:8px 0 0"><div style="font-size:14px;font-weight:bold;margin-bottom:4px">نظرة سريعة على الأولويات</div>'
            f'<table width="100%" cellpadding="0" cellspacing="0" role="presentation">{rows}</table></td></tr>')


def render(meta: dict, report: dict, arts: list, codes: list[str], preview_note: str = "") -> tuple[str, str, str, int]:
    by_id = {a["id"]: a for a in arts}
    all_codes = [p["code"] for p in meta["priorities"]]
    everyone = codes == ["ALL"]
    show = all_codes if everyone else [c for c in all_codes if c in codes]
    legis_ids = {a["id"] for a in arts if a.get("ty") in ("decree", "decision") and set(a["p"]) & set(show)}
    buckets = assign([a for a in arts if a["id"] not in legis_ids or not everyone], show)
    cap = MAX_EVENTS if len(show) > 2 else MAX_EVENTS * 2
    parts, texts, total, silent, ov = [], [], 0, [], []
    for c in show:
        pr = next(p for p in report["priorities"] if p["code"] == c)
        n_all = sum(1 for a in arts if c in a["p"])
        ov.append((pr["nameAr"], n_all, pr["prev"]))
        if everyone and not buckets[c]:
            if n_all == 0:
                silent.append(pr["nameAr"])
            continue
        h, t, n = section(c, buckets[c], meta, report, by_id, cap, n_all)
        parts.append(h)
        texts.append(t)
    total = len({a["id"] for a in arts if set(a["p"]) & set(show)})

    legis_html, legis_txt = "", ""
    legis = [a for a in arts if a["id"] in legis_ids]
    if legis:
        gs = events(legis)
        legis_html = (f'<tr><td style="padding:22px 0 4px;text-align:right"><div style="font-size:17px;font-weight:bold;color:{INK}">📜 المراسيم والقرارات</div></td></tr>'
                      + "".join(event_row(g, meta) for g in gs[:8]))
        legis_txt = "\n■ المراسيم والقرارات\n" + "\n".join(f"- {g[0]['t']} ({src_name(g[0], meta)})" for g in gs[:8]) + "\n"

    overall = digest_html(report.get("digest"), by_id, meta) if everyone else ""
    label = report["label"]
    names = "، ".join(next(p["nameAr"] for p in meta["priorities"] if p["code"] == c) for c in show) if not everyone else "كل الأولويات"
    subject = f"رصد الرؤية | {('أولوية ' + names) if len(show) == 1 else 'النشرة الأسبوعية'} | {label}"
    note = (f'<tr><td style="background:#fff3d6;padding:10px 14px;border-radius:6px;font-size:13px;line-height:1.7">{preview_note}</td></tr>'
            f'<tr><td style="height:12px"></td></tr>') if preview_note else ""
    prev_total = report.get("prevTotal")
    lead_line = (f'<b style="font-size:22px;color:{PURPLE}">{total}</b> خبرًا مرتبطًا بالرؤية هذا الأسبوع'
                 + (f' · {change_pill(total, prev_total)}' if isinstance(prev_total, int) and everyone else ""))
    silent_html = (f'<tr><td style="padding:14px 0 0;font-size:13px;color:{MUTED};text-align:right">لم تُرصد أخبار هذا الأسبوع لـ: {e("، ".join(silent))}</td></tr>') if silent else ""
    body = f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body dir="rtl" style="margin:0;padding:0;background:#f1f0f5;font-family:Tahoma,'Segoe UI',Arial,sans-serif;direction:rtl;text-align:right;color:{INK}">
<table width="100%" cellpadding="0" cellspacing="0" role="presentation" style="background:#f1f0f5"><tr><td align="center" style="padding:16px 8px">
<table width="600" cellpadding="0" cellspacing="0" role="presentation" dir="rtl" style="max-width:600px;width:100%;background:#ffffff;border-radius:10px;overflow:hidden">
<tr><td style="background:{PURPLE};padding:20px 24px;text-align:right">
  <div style="font-size:20px;font-weight:bold;color:#ffffff">رصد الرؤية</div>
  <div style="font-size:13px;color:#d9d4f0;margin-top:2px">النشرة الأسبوعية لرؤية عُمان 2040 · {e(label)}</div></td></tr>
<tr><td style="padding:18px 24px 24px">
<table width="100%" cellpadding="0" cellspacing="0" role="presentation" dir="rtl">
{note}<tr><td style="font-size:14px;text-align:right;padding-bottom:6px">{lead_line}</td></tr>
{f'<tr><td>{overall}</td></tr>' if overall else ''}
{overview(ov, report) if len(show) > 1 else ''}
{legis_html}{''.join(parts)}{silent_html}
<tr><td style="padding:26px 0 0;text-align:center"><a href="{SITE_URL}" style="display:inline-block;background:{PURPLE};color:#ffffff;text-decoration:none;padding:10px 22px;border-radius:6px;font-size:14px;font-weight:bold">كل الأخبار في منصة رصد الرؤية</a></td></tr>
<tr><td style="padding:18px 0 0;font-size:11px;color:{MUTED};line-height:1.7;text-align:right;border-top:1px solid {LINE}">
نشرة آلية: تُجمع الأخبار من المصادر العُمانية والعالمية وتُصنّف وفق أولويات رؤية عُمان 2040. يظهر الخبر الذي نشرته أكثر من صحيفة مرة واحدة مع عدد مصادره، والروابط تفتح الخبر في موقع الصحيفة الأصلية.</td></tr>
</table></td></tr></table></td></tr></table></body></html>"""
    text = (f"رصد الرؤية — النشرة الأسبوعية ({label})\nالأولويات: {names} — {total} خبرًا\n" + legis_txt + "".join(texts) + f"\nكل الأخبار: {SITE_URL}\n")
    return subject, body, text, total


# ---------------------------------------------------------------- الإرسال
def smtp_send(messages: list[EmailMessage]) -> None:
    user, pwd = os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
    if not user or not pwd:
        raise SystemExit("ينقص SMTP_USER أو SMTP_PASSWORD في أسرار GitHub.")
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT", "465")), context=ssl.create_default_context(), timeout=60) as s:
        s.login(user, pwd)
        for m in messages:
            s.send_message(m)


def message(to: str, subject: str, body: str, text: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = formataddr(("رصد الرؤية", os.getenv("SMTP_USER", "")))
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = make_msgid(domain="vision-news")
    m.set_content(text)
    m.add_alternative(body, subtype="html")
    return m


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["preview", "send", "render"])
    ap.add_argument("--week")
    ap.add_argument("--force", action="store_true", help="إعادة الإرسال حتى لو أُرسلت نشرة هذا الأسبوع")
    a = ap.parse_args(argv)
    meta, report, arts = load(a.week)
    valid = {p["code"] for p in meta["priorities"]}
    recipients, errors = parse_recipients(os.getenv("RECIPIENTS", ""), valid)
    enc = SITE.parent / "data" / "recipients.enc"
    if enc.exists():
        if not os.getenv("RECIPIENTS_KEY"):
            errors.append("توجد قائمة مشفّرة لكن السر RECIPIENTS_KEY غير مضاف في GitHub")
        else:
            from recipients import decrypt
            try:
                for r in decrypt(enc.read_text(encoding="utf-8"), os.environ["RECIPIENTS_KEY"]):
                    codes = [c for c in r.get("codes", []) if c == "ALL" or c in valid]
                    if r.get("active", True) and r.get("email") and codes and r["email"] not in {x["email"] for x in recipients}:
                        recipients.append({"email": r["email"], "codes": codes, "name": r.get("name", "")})
            except Exception:
                errors.append("تعذر فك القائمة المشفّرة: RECIPIENTS_KEY لا يطابق كلمة سر القائمة")
    for err in errors:
        print("تنبيه RECIPIENTS:", err)

    if a.mode == "render":  # لفحص الشكل محليًا
        subject, body, text, total = render(meta, report, arts, ["ALL"])
        (SITE.parent / "data" / "newsletter_preview.html").write_text(body, encoding="utf-8")
        print(subject, total)
        return 0

    log = read_json(STATE / "newsletter_log.json", [])
    if a.mode == "preview":
        counts = {}
        for r in recipients:
            for c in r["codes"]:
                counts[c] = counts.get(c, 0) + 1
        dist = "، ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "لا مستلمين بعد (أضف RECIPIENTS في الأسرار)"
        note = (f"<b>نسخة معاينة لك فقط.</b> عدد المستلمين: {len(recipients)} ({e(dist)}). كل مختص سيستلم أقسام أولوياته فقط. "
                f"للإرسال: GitHub ← Actions ← «النشرة الأسبوعية» ← Run workflow ← اختر send.")
        subject, body, text, total = render(meta, report, arts, ["ALL"], note)
        to = os.getenv("PREVIEW_TO") or os.getenv("SMTP_USER", "")
        smtp_send([message(to, "[معاينة] " + subject, body, text)])
        log.append({"at": now_iso(), "week": report["id"], "mode": "preview", "count": 1})
        print(f"أُرسلت المعاينة ({total} خبرًا).")
    else:
        if not recipients:
            raise SystemExit("لا يوجد مستلمون: أضف RECIPIENTS في أسرار GitHub.")
        if not a.force and any(x["week"] == report["id"] and x["mode"] == "send" for x in log):
            raise SystemExit(f"نشرة {report['label']} أُرسلت مسبقًا. استخدم force لإعادة الإرسال.")
        msgs = []
        for r in recipients:
            subject, body, text, total = render(meta, report, arts, r["codes"])
            msgs.append(message(r["email"], subject, body, text))
        smtp_send(msgs)
        log.append({"at": now_iso(), "week": report["id"], "mode": "send", "count": len(msgs)})
        print(f"أُرسلت {len(msgs)} نشرة.")
    write_json(STATE / "newsletter_log.json", log[-100:])  # بلا عناوين بريد
    return 0


if __name__ == "__main__":
    sys.exit(main())
