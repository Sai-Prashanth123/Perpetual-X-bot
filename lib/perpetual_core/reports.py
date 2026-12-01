"""Monthly client reports as Notion pages (X and LinkedIn), laid out like the agency's sample report:
banner + photo, Executive summary, Key metrics, then toggles (Highlights, Revenue Sharing, Analytics
Overview, All posts, Articles, Engagers). Pages live under one "Client Reports" page; an owner publishes
that page to the web once (Share > Publish > Allow editing) and every report under it is public.

    clients.report_day = 30  → made on the 30th (last day in Feb), covering the 1st to that day
    clients.report_day = 6   → made on the 6th, covering the 6th of last month to the 5th of this month

    python -m perpetual_core.jobs reports-tick                       # cron, hourly (retries until done)
    python -m perpetual_core.jobs reports-run 2026-11-01 2026-11-30 [handle ...]
"""

import calendar
import json
import re
import statistics
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import ledger, linkedin, notion_os
from .settings import env

HOUR = 9                         # make due reports from 09:00 agency time
CATCH_UP_DAYS = 2                # a missed due day is still made up to 2 days later
MAX_ENGAGERS = 100
ROWS_PER_CALL = 90               # Notion: at most 100 children per request
PAUSE_S = 0.35                   # Notion allows ~3 requests/second
DEFAULT_COVER = "https://www.notion.so/images/page-cover/gradients_8.png"


# ---------------------------------------------------------------- periods

def _add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def due_and_period(report_day, month_of):
    """(due date, start, end) of the report cycle that is due in the month of `month_of`."""
    y, m = month_of.year, month_of.month
    if report_day == 6:
        due = date(y, m, 6)
        return due, _add_months(date(y, m, 6), -1), date(y, m, 5)
    last = calendar.monthrange(y, m)[1]
    due = date(y, m, min(int(report_day or 30), last))
    return due, date(y, m, 1), due


def period_for(report_day, today):
    """(start, end) if a report is due today (or was due up to CATCH_UP_DAYS ago), else None."""
    if not report_day:
        return None
    for month_of in (today, _add_months(today.replace(day=1), -1)):
        due, start, end = due_and_period(report_day, month_of)
        if 0 <= (today - due).days <= CATCH_UP_DAYS:
            return start, end
    return None


def period_label(start, end):
    if start.day == 1 and start.month == end.month and start.year == end.year and             end.day >= min(30, calendar.monthrange(end.year, end.month)[1]):
        return start.strftime("%B %Y")
    if start.year == end.year:
        return f"{start.day} {start:%b} – {end.day} {end:%b %Y}"
    return f"{start.day} {start:%b %Y} – {end.day} {end:%b %Y}"


# ---------------------------------------------------------------- data

def _ts(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None


def _window(start, end, tz):
    return (datetime.combine(start, datetime.min.time(), tz),
            datetime.combine(end + timedelta(days=1), datetime.min.time(), tz))


def _n(v):
    return int(v or 0)


def _stats(values):
    vals = sorted(values, reverse=True)
    if not vals:
        return 0, 0, 0
    avg = sum(vals) / len(vals)
    excl = sum(vals[1:]) / (len(vals) - 1) if len(vals) > 1 else avg
    return round(avg), round(statistics.median(vals)), round(excl)


def fxprofile(handle, fetch=None):
    """Public X profile (bio, followers, verified, photo, banner) via api.fxtwitter.com; {} on failure."""
    if fetch:
        return fetch(handle) or {}
    u = {}
    for attempt in range(3):                 # it rate-limits bursts: back off and retry
        try:
            req = urllib.request.Request(f"https://api.fxtwitter.com/{handle}", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                u = (json.loads(r.read()) or {}).get("user") or {}
            break
        except Exception:  # noqa: BLE001
            time.sleep(2 * (attempt + 1))
    if not u:
        return {}
    return {"name": u.get("name"), "bio": u.get("description") or "", "followers": u.get("followers"),
            "verified": bool((u.get("verification") or {}).get("verified")),
            "avatar": (u.get("avatar_url") or "").replace("_normal.", "_400x400.") or None,
            "banner": f"{u['banner_url']}/1500x500" if u.get("banner_url") else None}


def public_photo(kind, handle, probe=None):
    """A public profile photo when the scraper has none (unavatar.io: LinkedIn / X). None if not found."""
    url = f"https://unavatar.io/{kind}/{handle}?fallback=false"
    if probe:
        return url if probe(url) else None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            ok = r.status == 200 and (r.headers.get("Content-Type") or "").startswith("image/")
        return url if ok else None
    except Exception:  # noqa: BLE001
        return None


def x_data(handle, start, end, tz, request=None, profile=None):
    if request is None:
        from . import console
        request = console._request
    lo, hi = _window(start, end, tz)
    posts, offset = [], 0
    while True:
        r = request("GET", f"/clients/{handle}/content",
                    params={"since": (start - timedelta(days=1)).isoformat(),
                            "until": (end + timedelta(days=1)).isoformat(), "limit": 100, "offset": offset}) or {}
        items = r.get("items") or []
        for t in items:
            at = _ts(t.get("created_at"))
            if at and lo <= at < hi and not t.get("is_reply") and not t.get("is_retweet") \
                    and (t.get("username") or handle).lower() == handle.lower():
                posts.append(t)
        offset += len(items)
        if len(items) < 100 or offset >= (r.get("total") or 0) or offset > 2000:
            break
    seen, uniq = set(), []
    for t in sorted(posts, key=lambda t: _ts(t["created_at"])):
        if t.get("tweet_id") not in seen:
            seen.add(t.get("tweet_id"))
            uniq.append(t)
    posts = uniq
    for t in posts:
        t["_at"] = _ts(t["created_at"]).astimezone(tz)
    views = [_n(t.get("view_count")) for t in posts]
    avg, median, excl = _stats(views)
    totals = {k: sum(_n(t.get(f)) for t in posts) for k, f in
              (("views", "view_count"), ("likes", "like_count"), ("reposts", "retweet_count"),
               ("replies", "reply_count"), ("quotes", "quote_count"), ("bookmarks", "bookmark_count"))}

    eng = request("GET", "/datasets/engagements",
                  params={"client": handle, "since": start.isoformat(), "limit": 10000, "format": "json"}) or []
    if isinstance(eng, dict):
        eng = eng.get("items") or []
    people = {}
    for e in eng:
        who = (e.get("engager_username") or "").strip()
        at = _ts(e.get("occurred_at"))
        kind = e.get("kind")
        if not who or who.lower() == handle.lower() or kind not in ("reply", "quote") or not at or not lo <= at < hi:
            continue
        p = people.setdefault(who.lower(), {"handle": who, "qts": 0, "replies": 0})
        p["qts" if kind == "quote" else "replies"] += 1
    engagers = sorted(people.values(), key=lambda p: (-(p["qts"] + p["replies"]), -p["qts"], p["handle"].lower()))
    for p in engagers:
        p["total"] = p["qts"] + p["replies"]
    for p in engagers[:MAX_ENGAGERS]:
        p.update({k: v for k, v in fxprofile(p["handle"], profile).items() if k in ("name", "bio", "followers",
                                                                                   "verified")})
        if not profile:
            time.sleep(0.4)
    me = fxprofile(handle, profile)
    return {"platform": "x", "posts": posts, "articles": [t for t in posts if t.get("article_title")],
            "totals": totals, "avg": avg, "median": median, "excl": excl, "engagers": engagers,
            "unique_engagers": len(engagers), "avatar": me.get("avatar") or (None if profile else public_photo("x", handle)),
            "banner": me.get("banner"),
            "followers": me.get("followers")}


def li_data(client, start, end, tz, request=None, photo=None):
    lo, hi = _window(start, end, tz)
    posts = []
    for p in linkedin.fetch(client, request):
        at = _ts(p.get("posted_at"))
        if at and lo <= at < hi and not p.get("is_repost"):
            p["_at"] = at.astimezone(tz)
            posts.append(p)
    posts.sort(key=lambda p: p["_at"])
    avg, median, excl = _stats([_n(p.get("reaction_count")) for p in posts])
    people = {}
    for p in posts:
        for c in p.get("comments") or []:
            key = (c.get("author_handle") or c.get("author_name") or "").lower()
            if not key or key == linkedin.vanity(client):
                continue
            e = people.setdefault(key, {"name": c.get("author_name") or key, "url": c.get("author_url"),
                                        "comments": 0})
            e["comments"] += 1
    engagers = sorted(people.values(), key=lambda e: (-e["comments"], e["name"].lower()))
    fol = [_n(p.get("author_followers")) for p in posts if p.get("author_followers")]
    return {"platform": "linkedin", "posts": posts,
            "totals": {"reactions": sum(_n(p.get("reaction_count")) for p in posts),
                       "comments": sum(_n(p.get("comment_count")) for p in posts)},
            "avg": avg, "median": median, "excl": excl, "engagers": engagers, "unique_engagers": len(engagers),
            "followers": fol[-1] if fol else None, "followers_change": (fol[-1] - fol[0]) if len(fol) > 1 else None,
            "avatar": (photo or public_photo)("linkedin", linkedin.vanity(client)), "banner": None}


# ---------------------------------------------------------------- Notion blocks

def _rt(text, bold=False, link=None, n=1900):
    text = str(text if text is not None else "")[:n]
    if not text:
        return []
    t = {"type": "text", "text": {"content": text}}
    if link:
        t["text"]["link"] = {"url": link}
    if bold:
        t["annotations"] = {"bold": True}
    return [t]


def _b(kind, rich, **extra):
    return {"object": "block", "type": kind, kind: {"rich_text": rich, **extra}}


def _table(header, rows):
    def row(cells):
        return {"object": "block", "type": "table_row",
                "table_row": {"cells": [c if isinstance(c, list) else _rt(c) for c in cells]}}
    return {"object": "block", "type": "table",
            "table": {"table_width": len(header), "has_column_header": True, "has_row_header": False,
                      "children": [row([_rt(h, bold=True) for h in header])] + [row(r) for r in rows]}}


def _toggle(title):
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": _rt(title), "is_toggleable": True}}


def _fmt(n):
    return f"{int(n or 0):,}"


def _day(d):
    return f"{d:%b} {d.day:02d}"


def _one_line(text, n=90):
    s = linkedin.plain(text or "") if "<" in (text or "") else (text or "")
    s = re.sub(r"https?://t\.co/\S+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:n - 1] + "…") if len(s) > n else (s or "(media post)")


def _post_title(p, platform):
    if platform == "x":
        return p.get("article_title") or _one_line(p.get("text"))
    return _one_line(p.get("headline") or p.get("text"))


def _post_metrics(p, platform):
    if platform == "x":
        return {"views": _n(p.get("view_count")), "likes": _n(p.get("like_count")),
                "bookmarks": _n(p.get("bookmark_count")), "reposts": _n(p.get("retweet_count")),
                "replies": _n(p.get("reply_count"))}
    return {"reactions": _n(p.get("reaction_count")), "comments": _n(p.get("comment_count"))}


def top_posts(data, k=3):
    key = "view_count" if data["platform"] == "x" else "reaction_count"
    return sorted(data["posts"], key=lambda p: -_n(p.get(key)))[:k]


def commentary(data, tops):
    """One short sentence per top post from the routine model, grounded in computed numbers. [] on failure."""
    from . import ai
    client = ai.client(timeout=45, max_retries=1)
    if not client or not tops:
        return []
    x = data["platform"] == "x"
    total = data["totals"]["views" if x else "reactions"] or 1
    avg = data["avg"] or 1
    facts = []
    for p in tops:
        m = _post_metrics(p, data["platform"])
        main = m["views" if x else "reactions"]
        facts.append({"text": _one_line(p.get("article_title") or p.get("text") or p.get("headline"), 400),
                      "is_article": bool(p.get("article_title")), "metrics": m,
                      "times_average": round(main / avg, 1), "share_of_period_pct": round(100 * main / total),
                      "has_media_link": "t.co/" in (p.get("text") or "")})
    prompt = ("You write one short, factual sentence of analysis for each of these top social posts in a client's "
              "monthly report. The post's counts are already shown right before your sentence, so do NOT repeat "
              "them; say why it stood out (format, hook, topic, how many times the average, its share of the "
              "period, saves vs likes). Use ONLY the given numbers and text; no hype, no invented facts; under 30 "
              "words each. Reply with a JSON array of strings, one per post, same order.\n\n"
              + json.dumps(facts, ensure_ascii=False))
    for attempt in range(3):                 # busy / rate-limited: wait and try again
        try:
            r = client.messages.create(model=env("PX_ROUTINE_MODEL") or "claude-haiku-5-5", max_tokens=2500,
                                       messages=[{"role": "user", "content": prompt}])
            txt = "".join(getattr(b, "text", "") for b in r.content)
            out = json.loads(txt[txt.index("["): txt.rindex("]") + 1])
            return [str(s).strip() for s in out][:len(tops)]
        except Exception as e:  # noqa: BLE001
            print(f"highlights commentary failed: {str(e)[:160]}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    return []


def page_blocks(client, data, start, end, notes=None):
    """(top-level blocks, [(toggle heading, children)]) for the report page."""
    x = data["platform"] == "x"
    t = data["totals"]
    posts = data["posts"]
    n = len(posts)
    if x:
        arts = len(data["articles"])
        summary = (_rt("Published ") + _rt(f"{n} posts", True) + _rt(f" ({arts} of them X Articles) - drawing ")
                   + _rt(f"{_fmt(t['views'])} views, {_fmt(t['likes'])} likes, {_fmt(t['reposts'])} reposts, "
                         f"{_fmt(t['replies'])} replies, {_fmt(t['quotes'])} quote tweets, and "
                         f"{_fmt(t['bookmarks'])} bookmarks", True)
                   + _rt(" from ") + _rt(f"{data['unique_engagers']} unique engagers", True) + _rt("."))
        metrics = [("📝 Posts published", n), ("📰 X Articles", arts), ("👀 Total views", t["views"]),
                   ("👍 Total likes", t["likes"]), ("🔁 Total reposts", t["reposts"]),
                   ("💬 Total replies", t["replies"]), ("❝ Total quote tweets", t["quotes"]),
                   ("🔖 Total bookmarks", t["bookmarks"]), ("👥 Unique engagers", data["unique_engagers"]),
                   ("📈 Avg views/post", data["avg"]), ("📊 Median views/post", data["median"]),
                   ("📉 Avg excl. top post", data["excl"])]
    else:
        summary = (_rt("Published ") + _rt(f"{n} posts", True) + _rt(" - drawing ")
                   + _rt(f"{_fmt(t['reactions'])} reactions and {_fmt(t['comments'])} comments", True)
                   + _rt(" from ") + _rt(f"{data['unique_engagers']} unique commenters", True) + _rt("."))
        metrics = [("📝 Posts published", n), ("👍 Total reactions", t["reactions"]),
                   ("💬 Total comments", t["comments"]), ("👥 Unique commenters", data["unique_engagers"]),
                   ("📈 Avg reactions/post", data["avg"]), ("📊 Median reactions/post", data["median"]),
                   ("📉 Avg excl. top post", data["excl"])]
        if data.get("followers"):
            ch = data.get("followers_change")
            metrics.append(("👤 Followers", _fmt(data["followers"]) + (f" ({ch:+,})" if ch else "")))
    top = [_b("heading_2", _rt("Executive summary")), _b("quote", summary),
           _b("heading_3", _rt("Key metrics")),
           _table(["Metric", "Value"], [[_rt(k), _rt(v if isinstance(v, str) else _fmt(v), True)] for k, v in metrics])]

    toggles = []
    # Highlights
    tops = top_posts(data)
    notes = commentary(data, tops) if notes is None else notes
    labels = ["Top post", "Runner-up", "Third"]
    items = []
    for i, p in enumerate(tops):
        m = _post_metrics(p, data["platform"])
        kind = " - X Article." if x and p.get("article_title") else "."
        head = f"{labels[i]} ({_day(p['_at'])}){kind} "
        if x:
            nums = f"{_fmt(m['views'])} views, {_fmt(m['likes'])} likes, {_fmt(m['bookmarks'])} bookmarks"
            if m["reposts"] >= 10:
                nums += f", {_fmt(m['reposts'])} reposts"
        else:
            nums = (f"{_fmt(m['reactions'])} reaction{'s' * (m['reactions'] != 1)}, "
                    f"{_fmt(m['comments'])} comment{'s' * (m['comments'] != 1)}")
        rich = (_rt(head, True) + _rt(_post_title(p, data["platform"]), link=p.get("url"))
                + _rt(f" - {nums}.", True))
        if i < len(notes) and notes[i]:
            rich += _rt(" " + notes[i])
        items.append(_b("bulleted_list_item", rich))
    toggles.append((_toggle("Highlights"), items or [_b("paragraph", _rt("No posts in this period."))]))
    empty = [_b("paragraph", [])]
    if x:
        toggles.append((_toggle("Revenue Sharing"), empty))
        toggles.append((_toggle("📈 Analytics Overview (from X Creator Studio)"), empty))
    else:
        toggles.append((_toggle("📈 Analytics Overview (from LinkedIn analytics)"), empty))
    # All posts
    if x:
        rows = [[str(i), _day(p["_at"]), _post_title(p, "x"), _fmt(p.get("view_count")), _fmt(p.get("like_count")),
                 _fmt(p.get("retweet_count")), _fmt(p.get("reply_count")), _fmt(p.get("bookmark_count")),
                 _rt("Read", link=p.get("url"))] for i, p in enumerate(posts, 1)]
        table = _table(["#", "Date", "Post", "Views", "Likes", "Reposts", "Replies", "Bookmarks", "Link"], rows)
    else:
        rows = [[str(i), _day(p["_at"]), _post_title(p, "linkedin"), _fmt(p.get("reaction_count")),
                 _fmt(p.get("comment_count")), _rt("Read", link=p.get("url"))] for i, p in enumerate(posts, 1)]
        table = _table(["#", "Date", "Post", "Reactions", "Comments", "Link"], rows)
    toggles.append((_toggle(f"📝 All posts published ({n})"), [table] if posts else empty))
    if x:
        arts = data["articles"]
        rows = [[str(i), _day(p["_at"]), p.get("article_title"), _rt("Read", link=p.get("url"))]
                for i, p in enumerate(arts, 1)]
        toggles.append((_toggle(f"📰 Articles published ({len(arts)})"),
                        [_table(["#", "Date", "Title", "Link"], rows)] if arts else empty))
        eng = data["engagers"][:MAX_ENGAGERS]
        rows = [[_rt(e.get("name") or e["handle"], link=f"https://x.com/{e['handle']}"), _one_line(e.get("bio"), 120)
                 if e.get("bio") else "", _fmt(e.get("followers")) if e.get("followers") is not None else "",
                 str(e["qts"]), str(e["replies"]), str(e["total"]), "✅" if e.get("verified") else "",
                 f"@{e['handle']}"] for e in eng]
        toggles.append((_toggle("👥 Engagers"), [_table(["Name", "Bio", "Followers", "QTs", "Replies", "Total",
                                                         "Verified", "X handle"], rows)] if eng else empty))
    else:
        eng = data["engagers"][:MAX_ENGAGERS]
        rows = [[_rt(e["name"], link=e.get("url")), str(e["comments"])] for e in eng]
        toggles.append((_toggle("👥 Engagers"),
                        [_table(["Name", "Comments"], rows)] if eng else
                        [_b("paragraph", _rt("No comments captured in this period."))]))
    return top, toggles


# ---------------------------------------------------------------- Notion writes

def _api(tok, method, path, body=None, call=None):
    out = notion_os._api(tok, method, path, body, call)
    if not call:
        time.sleep(PAUSE_S)
    return out


def hub(conn, tok, call=None):
    row = conn.execute("SELECT * FROM report_hub WHERE id = 1").fetchone()
    if row and row["page_id"]:
        return row
    page = _api(tok, "POST", "/pages", {
        "parent": {"type": "workspace", "workspace": True},
        "icon": {"type": "emoji", "emoji": "📊"},
        "properties": {"title": {"title": _rt("Client Reports")}},
        "children": [_b("paragraph", _rt("Monthly client reports, made by Agency Bot. Publish this page to the web "
                                         "once (Share > Publish > Allow editing) and every report below it is "
                                         "public and editable."))]}, call)
    conn.execute("""INSERT INTO report_hub(id, page_id, url) VALUES (1,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET page_id = EXCLUDED.page_id, url = EXCLUDED.url""",
                 (page["id"], page.get("url")))
    conn.commit()
    return conn.execute("SELECT * FROM report_hub WHERE id = 1").fetchone()


def _append_table(tok, parent_id, table, call):
    """Append a table under `parent_id`, rows in chunks (Notion: 100 children per request)."""
    rows = table["table"]["children"]
    first = {**table, "table": {**table["table"], "children": rows[:ROWS_PER_CALL]}}
    res = _api(tok, "PATCH", f"/blocks/{parent_id}/children", {"children": [first]}, call)
    tid = res["results"][0]["id"]
    for i in range(ROWS_PER_CALL, len(rows), ROWS_PER_CALL):
        _api(tok, "PATCH", f"/blocks/{tid}/children", {"children": rows[i:i + ROWS_PER_CALL]}, call)


def write_page(tok, parent_id, title, data, top, toggles, call=None):
    body = {"parent": {"type": "page_id", "page_id": parent_id},
            "properties": {"title": {"title": _rt(title, n=200)}},
            "cover": {"type": "external", "external": {"url": data.get("banner") or DEFAULT_COVER}},
            "children": top}
    body["icon"] = ({"type": "external", "external": {"url": data["avatar"]}} if data.get("avatar")
                    else {"type": "emoji", "emoji": "💼" if data["platform"] == "linkedin" else "📈"})
    page = _api(tok, "POST", "/pages", body, call)
    pid = page["id"]
    for head, children in toggles:
        tables = [c for c in children if c["type"] == "table"]
        rest = [c for c in children if c["type"] != "table"]
        res = _api(tok, "PATCH", f"/blocks/{pid}/children",
                   {"children": [{**head, "heading_2": {**head["heading_2"], "children": rest[:ROWS_PER_CALL]}}]
                    if rest else [head]}, call)
        hid = res["results"][0]["id"]
        for tbl in tables:
            _append_table(tok, hid, tbl, call)
    return page


def report_title(client, platform, start, end):
    return f"{client['display_name']} - {'X' if platform == 'x' else 'LinkedIn'} Monthly Report · {period_label(start, end)}"


def make(conn, client, start, end, tok=None, call=None, request=None, profile=None, notes=None, remake=False,
         instructions=None, custom=None):
    """Build and publish one report. Returns {"url", "title"}; reuses an existing one unless remake."""
    from . import connections, standup
    old = conn.execute("SELECT * FROM monthly_reports WHERE handle = %s AND period_start = %s",
                       (client["handle"], start)).fetchone()
    if old and not remake:
        return {"url": old["url"], "title": old["title"], "existing": True}
    if tok is None:
        tok = connections.token(conn, connections.AGENCY, "notion")
    tz = ZoneInfo(standup.config(conn)["timezone"])
    conn.commit()            # gathering takes minutes: never sit in an open transaction (Neon drops it)
    platform = "linkedin" if client["platform"] == "linkedin" else "x"
    photo = (lambda kind, h: profile(h).get("avatar")) if profile else None
    data = (li_data(client, start, end, tz, request, photo) if platform == "linkedin"
            else x_data(client["handle"], start, end, tz, request, profile))
    top, toggles = page_blocks(client, data, start, end, notes)
    wants = "\n".join(x.strip() for x in (client.get("report_notes"), instructions) if x and x.strip())
    if wants:                # the client's standing requirements + this request's: extra sections
        toggles += (custom or custom_sections)(client, data, start, end, wants)
    w = ledger.connect()     # a fresh connection for the writes (the first may have been dropped meanwhile)
    try:
        return _publish(w, client, start, end, tok, call, data, top, toggles, platform, old)
    finally:
        w.close()


def _publish(conn, client, start, end, tok, call, data, top, toggles, platform, old):
    h = hub(conn, tok, call)
    title = report_title(client, platform, start, end)
    page = write_page(tok, h["page_id"], title, data, top, toggles, call)
    if old and old["page_id"]:
        try:
            _api(tok, "PATCH", f"/pages/{old['page_id']}", {"archived": True}, call)
        except Exception:  # noqa: BLE001
            pass
    conn.execute("""INSERT INTO monthly_reports(handle, period_start, period_end, platform, title, page_id, url)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (handle, period_start) DO UPDATE SET period_end = EXCLUDED.period_end,
                      title = EXCLUDED.title, page_id = EXCLUDED.page_id, url = EXCLUDED.url, created_at = now()""",
                 (client["handle"], start, end, platform, title, page["id"], page.get("url")))
    conn.commit()
    return {"url": page.get("url"), "title": title, "posts": len(data["posts"])}


def _dm_owners(made, hub_url, dm=None):
    from . import notify
    if not made:
        return 0
    lines = ["📊 *Monthly reports ready* (public, anyone with the link can view and edit):"]
    lines += [f"• <{r['url']}|{r['title']}>" for r in made]
    if hub_url:
        lines.append(f"All reports: <{hub_url}|Client Reports>")
    return (dm or notify.dm)(notify.owners(), "\n".join(lines))


def due(conn, today):
    out = []
    for c in conn.execute("SELECT * FROM clients WHERE active AND report_day IS NOT NULL ORDER BY handle").fetchall():
        p = period_for(c["report_day"], today)
        if p and not conn.execute("SELECT 1 FROM monthly_reports WHERE handle = %s AND period_start = %s",
                                  (c["handle"], p[0])).fetchone():
            out.append((c, p[0], p[1]))
    return out


def run(conn, items, tok=None, call=None, request=None, profile=None, dm=None, notes=None, remake=False):
    """Make each (client, start, end); DM the owners one message with every new link."""
    from . import connections
    lines, made = [], []
    if tok is None:
        try:
            tok = connections.token(conn, connections.AGENCY, "notion")
        except connections.NotConnected as e:
            return [f"skipped: {e}"]
    conn.commit()
    for c, start, end in items:
        ic = ledger.connect()            # one short-lived connection per report (each takes minutes)
        try:
            r = make(ic, c, start, end, tok, call, request, profile, notes, remake)
        except Exception as e:  # noqa: BLE001 — console / Notion down: the next run tries again
            lines.append(f"{c['handle']}: failed, will retry: {str(e)[:200]}")
            continue
        finally:
            ic.close()
        lines.append(f"{c['handle']}: {r['title']} → {r['url']}")
        if not r.get("existing"):
            made.append(r)
    hc = ledger.connect()
    try:
        h = hc.execute("SELECT url FROM report_hub WHERE id = 1").fetchone()
    finally:
        hc.close()
    _dm_owners(made, h and h["url"], dm)
    return lines


def tick(conn, now=None, **kw):
    from . import standup
    tz = ZoneInfo(standup.config(conn)["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    if now.hour < HOUR:
        return []
    items = due(conn, now.date())
    return run(conn, items, **kw) if items else []


# ---------------------------------------------------------------- custom requirements

def _facts(client, data, start, end):
    """The report's data, compact, for the model to answer custom requirements from (nothing else)."""
    x = data["platform"] == "x"
    posts = [{"date": p["_at"].strftime("%Y-%m-%d"), "weekday": p["_at"].strftime("%A"),
              "hour": p["_at"].hour, "title": _post_title(p, data["platform"]), "url": p.get("url"),
              **({"article": bool(p.get("article_title")), "quote": bool(p.get("is_quote"))} if x else {}),
              **_post_metrics(p, data["platform"]), **({"quotes": _n(p.get("quote_count"))} if x else {})}
             for p in data["posts"]]
    eng = [{k: v for k, v in e.items() if k in ("handle", "name", "followers", "qts", "replies", "total",
                                                    "verified", "comments")} for e in data["engagers"][:40]]
    return {"client": client["display_name"], "platform": data["platform"], "period": [str(start), str(end)],
            "totals": data["totals"], "avg": data["avg"], "median": data["median"], "avg_excl_top": data["excl"],
            "unique_engagers": data["unique_engagers"], "followers": data.get("followers"),
            "posts": posts, "top_engagers": eng}


def custom_sections(client, data, start, end, wants):
    """Extra report sections for custom requirements, written by the model from the report's own data.
    Returns [(toggle heading, blocks)]; a section saying what failed if the model can't answer."""
    from . import ai, workspace
    prompt = ("You add sections to a client's monthly social-media report (a Notion page). Requirements:\n"
              f"{wants}\n\nWrite ONLY the requested sections, from ONLY the data below (no invented numbers; "
              "if the data can't answer something, say so in one line). Format: each section starts with a line "
              "'## <section title>' (an emoji first is fine), then short bullets ('- '), numbered lines, or "
              "paragraphs; **bold** and [text](url) links allowed; no tables, no code blocks, no preamble.\n\n"
              "DATA:\n" + json.dumps(_facts(client, data, start, end), ensure_ascii=False, default=str))
    client_ai = ai.client(timeout=120, max_retries=1)
    text = ""
    for attempt in range(3):
        if not client_ai:
            break
        try:
            r = client_ai.messages.create(model=env("PX_REPORT_MODEL") or "claude-sonnet-5-5", max_tokens=6000,
                                          messages=[{"role": "user", "content": prompt}])
            text = "".join(getattr(b, "text", "") for b in r.content).strip()
            if text:
                break
        except Exception as e:  # noqa: BLE001
            print(f"custom sections failed: {str(e)[:160]}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    if not text:
        return [(_toggle("📌 Custom requirements"),
                 [_b("paragraph", _rt("Couldn't write this section automatically (the model was unavailable). "
                                      "Requirements: " + wants))])]
    return md_sections(text, workspace.md_to_blocks)


def md_sections(text, to_blocks=None, default_title="📌 Custom requirements"):
    """'## Title' + markdown body → [(toggle heading, blocks)]. Text before the first '## ' is dropped; with
    no '## ' at all the whole text is one section."""
    if to_blocks is None:
        from .workspace import md_to_blocks as to_blocks
    text = re.sub(r"^```\w*\s*|\s*```$", "", (text or "").strip())
    parts, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+)$", line.strip())
        if m:
            cur = [m.group(1).strip(), []]
            parts.append(cur)
        elif cur is not None:
            cur[1].append(line)
    if not parts and text:
        parts = [[default_title, text.splitlines()]]
    return [(_toggle(title[:180]), to_blocks("\n".join(body).strip())[:ROWS_PER_CALL] or [_b("paragraph", [])])
            for title, body in parts]


def add_section(conn, client, title, content, start=None, replace=True, tok=None, call=None):
    """Append (or replace, same title) a toggle section on the client's report (latest, or the one starting
    on `start`). Returns the report row."""
    from . import connections
    q = "SELECT * FROM monthly_reports WHERE handle = %s" + (" AND period_start = %s" if start else "") + \
        " ORDER BY period_end DESC LIMIT 1"
    rep = conn.execute(q, (client["handle"], start) if start else (client["handle"],)).fetchone()
    if not rep:
        raise RuntimeError(f"{client['display_name']} has no monthly report yet")
    if tok is None:
        tok = connections.token(conn, connections.AGENCY, "notion")
    conn.commit()
    sections = md_sections(content if content.lstrip().startswith("##") else f"## {title}\n{content}")
    if replace:
        want = {h["heading_2"]["rich_text"][0]["text"]["content"].strip().lower() for h, _ in sections}
        kids = _api(tok, "GET", f"/blocks/{rep['page_id']}/children?page_size=100", None, call).get("results") or []
        for b in kids:
            if b.get("type") == "heading_2":
                t = "".join(x.get("plain_text") or x.get("text", {}).get("content", "")
                            for x in b["heading_2"].get("rich_text") or []).strip().lower()
                if t in want:
                    _api(tok, "DELETE", f"/blocks/{b['id']}", None, call)
    for head, blocks in sections:
        _api(tok, "PATCH", f"/blocks/{rep['page_id']}/children",
             {"children": [{**head, "heading_2": {**head["heading_2"], "children": blocks}}]}, call)
    return rep


def do_request(req_id, make_fn=None, dm=None):
    """Background job: make the requested report (remake, with its requirements) and DM the requester."""
    from . import notify
    conn = ledger.connect()
    try:
        r = conn.execute("UPDATE report_requests SET status = 'running' WHERE id = %s AND status = 'queued' "
                         "RETURNING *", (req_id,)).fetchone()
        conn.commit()
        if not r:
            return f"request {req_id}: not queued"
        c = conn.execute("SELECT * FROM clients WHERE handle = %s", (r["handle"],)).fetchone()
        who = [r["requested_by"]] if r["requested_by"] else notify.owners()
        try:
            res = (make_fn or make)(conn, c, r["period_start"], r["period_end"], remake=True,
                                    instructions=r["instructions"])
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            w = ledger.connect()
            w.execute("UPDATE report_requests SET status='failed', result=%s, done_at=now() WHERE id=%s",
                      (str(e)[:500], req_id))
            w.commit()
            w.close()
            (dm or notify.dm)(who, f"⚠️ Couldn't make {c['display_name']}'s report: {str(e)[:300]}. Ask me to try again.")
            return f"request {req_id}: failed: {e}"
        w = ledger.connect()
        w.execute("UPDATE report_requests SET status='done', result=%s, done_at=now() WHERE id=%s",
                  (res.get("url"), req_id))
        w.commit()
        w.close()
        (dm or notify.dm)(who, f"📊 Done: <{res['url']}|{res['title']}>"
                               + (" (with your requirements)" if r["instructions"] else ""))
        return f"request {req_id}: {res['url']}"
    finally:
        conn.close()


# ---------------------------------------------------------------- tools

def _find(conn, who):
    w = (who or "").strip().lstrip("@").lower()
    return conn.execute("""SELECT * FROM clients WHERE active AND (lower(handle) = %s OR lower(display_name) = %s
                           OR lower(split_part(display_name,' ',1)) = %s) ORDER BY handle LIMIT 1""",
                        (w, w, w)).fetchone()


def _ok(**d):
    return json.dumps({"success": True, **d}, ensure_ascii=False, default=str)


def _err(e):
    return json.dumps({"success": False, "error": str(e)})


def _spawn(req_id):
    import os
    import subprocess
    subprocess.Popen(["/opt/hermes/.venv/bin/python", "-m", "perpetual_core.jobs", "report-request", str(req_id)],
                     env={**os.environ, "PYTHONPATH": "/opt/perpetual/pylib"}, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def monthly_report(params, **_):
    from . import connections, guard
    user = connections.current_user()
    if user not in guard.owners():
        return _err("only the agency owners can make monthly reports by hand")
    conn = ledger.connect()
    try:
        c = _find(conn, params.get("client"))
        if not c:
            return _err(f"no active client {params.get('client')!r}")
        start, end = date.fromisoformat(params["start"]), date.fromisoformat(params["end"])
        if end < start:
            return _err("end is before start")
        req = conn.execute("""INSERT INTO report_requests(handle, period_start, period_end, instructions, requested_by)
                              VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                           (c["handle"], start, end, (params.get("instructions") or "").strip() or None,
                            user)).fetchone()
        conn.commit()
        _spawn(req["id"])
        return _ok(started=True, client=c["display_name"], period=[str(start), str(end)],
                   standing_requirements=c.get("report_notes"),
                   note="Being made in the background (5-15 minutes on this server); the person gets a DM with the "
                        "link when it's ready. Any earlier report for the same period is replaced. Say exactly that.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def report_requirements(params, **_):
    from . import connections, guard
    if connections.current_user() not in guard.owners():
        return _err("only the agency owners can change report requirements")
    conn = ledger.connect()
    try:
        c = _find(conn, params.get("client"))
        if not c:
            return _err(f"no active client {params.get('client')!r}")
        text = (params.get("requirements") or "").strip()
        if params.get("append") and c.get("report_notes") and text:
            text = c["report_notes"].rstrip() + "\n" + text
        conn.execute("UPDATE clients SET report_notes = %s WHERE handle = %s", (text or None, c["handle"]))
        conn.commit()
        return _ok(client=c["display_name"], requirements=text or None,
                   note="Used in every report from now on (scheduled and by hand). Existing reports are unchanged; "
                        "remake one with monthly_report to apply them now.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def report_section(params, **_):
    conn = ledger.connect()
    try:
        c = _find(conn, params.get("client"))
        if not c:
            return _err(f"no active client {params.get('client')!r}")
        start = date.fromisoformat(params["start"]) if params.get("start") else None
        rep = add_section(conn, c, params.get("title") or "📌 Notes", params.get("content") or "", start,
                          replace=params.get("replace", True))
        return _ok(report=rep["title"], url=rep["url"], note="Section added at the end of the report.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def client_reports(params, **_):
    conn = ledger.connect()
    try:
        h = conn.execute("SELECT url FROM report_hub WHERE id = 1").fetchone()
        rows = conn.execute("""SELECT r.handle, r.title, r.url, r.period_start, r.period_end FROM monthly_reports r
                               ORDER BY r.period_end DESC, r.handle LIMIT 20""").fetchall()
        sched = conn.execute("""SELECT handle, display_name, platform, report_day, report_notes FROM clients
                                WHERE active AND report_day IS NOT NULL ORDER BY report_day, handle""").fetchall()
        return _ok(hub=h and h["url"], reports=rows, schedule=sched,
                   note="report_day 30 = made on the 30th for the 1st-30th; 6 = made on the 6th for the 6th of "
                        "last month to the 5th.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


_S = {"type": "string"}
TOOLS = [
    ("monthly_report", monthly_report,
     "Owners: make (or remake) a client's monthly report as a public Notion page (X or LinkedIn, by the "
     "client's platform) for a date range, in the background; the asker gets a DM with the link. Put any custom "
     "requirements for this report in `instructions` (e.g. 'add a section on which weekday did best', 'list the "
     "top 5 posts by bookmarks', 'compare articles vs short posts'); they become extra sections written from "
     "the report's data. The standard sections (summary, metrics, highlights, posts, articles, engagers) are "
     "always there.",
     {"client": {**_S, "description": "Client handle or name."},
      "start": {**_S, "description": "YYYY-MM-DD (first day, inclusive)."},
      "end": {**_S, "description": "YYYY-MM-DD (last day, inclusive)."},
      "instructions": {**_S, "description": "Custom requirements for this report (extra sections). Optional."}},
     ["client", "start", "end"]),
    ("report_requirements", report_requirements,
     "Owners: set a client's STANDING report requirements, used in every future monthly report (e.g. 'always "
     "add a Top 5 by bookmarks section'). Empty requirements clears them.",
     {"client": _S, "requirements": _S,
      "append": {"type": "boolean", "description": "Add to the existing requirements instead of replacing."}},
     ["client", "requirements"]),
    ("report_section", report_section,
     "Add (or replace, same title) a section at the end of a client's existing monthly report, with content you "
     "wrote (markdown: '- ' bullets, numbered lines, **bold**, [text](url); several sections = several '## Title' "
     "lines). Use for 'add X to Gil's report' when you already have the content; fast, no rebuild.",
     {"client": _S, "title": {**_S, "description": "Section title (emoji first is fine)."},
      "content": {**_S, "description": "Markdown body."},
      "start": {**_S, "description": "Report's first day YYYY-MM-DD (default: the latest report)."},
      "replace": {"type": "boolean", "description": "Replace a section with the same title (default true)."}},
     ["client", "title", "content"]),
    ("client_reports", client_reports,
     "Monthly client reports: the 'Client Reports' Notion link, the latest reports with links, the schedule "
     "(who gets one on the 30th / the 6th) and each client's standing requirements.", {}, []),
]


def register(ctx, toolset="reports"):
    for name, fn, description, props, required in TOOLS:
        ctx.register_tool(name=name, toolset=toolset, handler=fn,
                          schema={"name": name, "description": description,
                                  "parameters": {"type": "object", "properties": props, "required": required}})


if __name__ == "__main__":
    print(__doc__, file=sys.stderr)
