"""Offline tests: monthly client reports in Notion (fake console, fake Notion, fake X profiles, fake DMs).

    DATABASE_URL=postgresql://... uv run --no-project --with "psycopg[binary]" --with tzdata tests/test_reports.py
"""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.update(HQ_SLACK_CHANNEL="CHQ", OWNER_SLACK_IDS="UOWNER,UOWNER2")

from perpetual_core import ledger, reports, standup  # noqa: E402

UTC = timezone.utc
NL = chr(10)


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    print(f"ok   {msg}")


def tweet(i, day, views, likes=1, reply=False, article=None, user="alex_t", bm=0, rt=0, q=0, rp=0):
    return {"tweet_id": str(i), "url": f"https://x.com/{user}/status/{i}", "username": user,
            "created_at": datetime(2026, 11, day, 12, tzinfo=UTC).isoformat(), "text": f"Post {i} https://t.co/x",
            "view_count": views, "like_count": likes, "bookmark_count": bm, "retweet_count": rt, "quote_count": q,
            "reply_count": rp, "is_reply": reply, "is_retweet": False, "article_title": article}


class Console:
    def __init__(self):
        self.tweets = ([tweet(1, 10, 42000, 110, bm=296), tweet(2, 17, 28000, 170, article="Distribution Machine",
                                                                   bm=380, rt=19),
                        tweet(3, 7, 24000, 63, article="Mental Model", bm=189), tweet(4, 3, 1000),
                        tweet(5, 5, 9999, reply=True), tweet(6, 31 - 1, 500)]
                       + [tweet(100 + i, 1 + i % 28, 100) for i in range(120)]       # forces paging + big table
                       + [{**tweet(7, 2, 1), "created_at": "2026-10-31T10:00:00+00:00"}])   # before the period
        self.eng = [{"engager_username": "Kenny_GTM", "kind": "quote", "occurred_at": "2026-11-10T13:00:00Z"},
                    {"engager_username": "Kenny_GTM", "kind": "reply", "occurred_at": "2026-11-11T13:00:00Z"},
                    {"engager_username": "kenny_gtm", "kind": "reply", "occurred_at": "2026-11-12T13:00:00Z"},
                    {"engager_username": "nifinet", "kind": "reply", "occurred_at": "2026-11-12T13:00:00Z"},
                    {"engager_username": "alex_t", "kind": "reply", "occurred_at": "2026-11-12T13:00:00Z"},
                    {"engager_username": "late", "kind": "reply", "occurred_at": "2026-12-03T13:00:00Z"},
                    {"engager_username": "liker", "kind": "like", "occurred_at": "2026-11-12T13:00:00Z"}]
        self.down = False

    def __call__(self, method, path, params=None, **_):
        if self.down:
            raise RuntimeError("console GET -> HTTP 502")
        if path.endswith("/content"):
            off, lim = params["offset"], params["limit"]
            return {"total": len(self.tweets), "items": self.tweets[off:off + lim]}
        if path == "/datasets/engagements":
            return self.eng
        if path == "/harvest/posts":
            items = [{"activity_id": f"a{i}", "author_handle": "maxp", "author_followers": 14000 + i,
                      "url": f"https://linkedin.com/posts/a{i}", "headline": f"Headline {i}",
                      "text": f"<p>LinkedIn post {i}</p>", "posted_at": f"2026-11-{10 + i:02d}T09:00:00+00:00",
                      "reaction_count": 10 * (i + 1), "comment_count": i, "is_repost": i == 3,
                      "comments": [{"author_name": "Kent Doyle", "author_handle": "kentdoyle",
                                    "author_url": "https://linkedin.com/in/kentdoyle", "text": "Nice"}]}
                     for i in range(4)]
            return {"total": len(items), "items": items if params["offset"] == 0 else []}
        raise AssertionError(path)


class Notion:
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        self.n += 1
        if method == "POST" and path == "/pages":
            return {"id": f"page{self.n}", "url": f"https://notion.so/page{self.n}"}
        if method == "PATCH" and path.endswith("/children"):
            return {"results": [{"id": f"blk{self.n}-{i}"} for i, _ in enumerate(body["children"])]}
        return {}


def profile(handle):
    return {"name": handle.title(), "bio": f"bio of {handle}", "followers": 168, "verified": True,
            "avatar": "https://pbs.twimg.com/a_400x400.jpg", "banner": "https://pbs.twimg.com/b/1500x500"}


def depth(blocks):
    d = 0
    for b in blocks or []:
        kid = b[b["type"]].get("children") if isinstance(b.get(b.get("type")), dict) else None
        d = max(d, 1 + depth(kid) if kid else 1)
    return d


def main():
    D = date
    # periods
    check(reports.period_for(30, D(2026, 11, 30)) == (D(2026, 11, 1), D(2026, 11, 30)), "30th: 1st-30th")
    check(reports.period_for(30, D(2027, 2, 28)) == (D(2027, 2, 1), D(2027, 2, 28)), "Feb: made on the last day")
    check(reports.period_for(30, D(2026, 12, 1)) == (D(2026, 11, 1), D(2026, 11, 30)), "a missed 30th is made up")
    check(reports.period_for(30, D(2026, 12, 29)) is None and reports.period_for(30, D(2026, 12, 3)) is None,
          "not due on other days")
    check(reports.period_for(6, D(2027, 1, 6)) == (D(2026, 12, 6), D(2027, 1, 5)), "6th: 6th of last month to 5th")
    check(reports.period_for(6, D(2026, 12, 7)) == (D(2026, 11, 6), D(2026, 12, 5)), "a missed 6th is made up")
    check(reports.period_label(D(2026, 11, 1), D(2026, 11, 30)) == "November 2026"
          and reports.period_label(D(2026, 12, 6), D(2027, 1, 5)) == "6 Dec 2026 – 5 Jan 2027", "period labels")

    conn = ledger.connect()
    ledger.ensure_schema(conn)
    standup.update_config(conn, timezone="Asia/Kolkata")
    for t in ("monthly_reports", "report_hub"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("DELETE FROM clients WHERE handle IN ('alex_t','maxp_t')")
    conn.execute("""INSERT INTO clients(handle, display_name, platform, linkedin_url, report_day) VALUES
                    ('alex_t','Alex Vacca','x',NULL,6),
                    ('maxp_t','Max P','linkedin','https://www.linkedin.com/in/maxp/',30)""")
    conn.commit()
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Kolkata")
    con = Console()
    for c in con.tweets:
        c["username"] = "alex_t"
    d = reports.x_data("alex_t", D(2026, 11, 1), D(2026, 11, 30), tz, con, profile)
    check(len(d["posts"]) == 125, "posts: replies and out-of-period tweets left out, all pages read")
    check(len(d["articles"]) == 2 and d["totals"]["views"] == 42000 + 28000 + 24000 + 1000 + 500 + 12000,
          "articles counted, totals summed")
    views = sorted([p["view_count"] for p in d["posts"]], reverse=True)
    check(d["median"] == 100 and d["excl"] == round(sum(views[1:]) / (len(views) - 1)), "median and avg excl. top")
    e = d["engagers"]
    check([x["handle"] for x in e] == ["Kenny_GTM", "nifinet"] and e[0]["qts"] == 1 and e[0]["replies"] == 2
          and e[0]["total"] == 3, "engagers grouped (case-insensitive), client / likes / out-of-period left out")
    check(d["unique_engagers"] == 2 and e[0]["bio"] == "bio of Kenny_GTM" and e[0]["verified"], "engager profiles")

    top, toggles = reports.page_blocks({"display_name": "Alex Vacca"}, d, D(2026, 11, 1), D(2026, 11, 30), notes=[])
    titles = [h["heading_2"]["rich_text"][0]["text"]["content"] for h, _ in toggles]
    check(titles == ["Highlights", "Revenue Sharing", "📈 Analytics Overview (from X Creator Studio)",
                     "📝 All posts published (125)", "📰 Articles published (2)", "👥 Engagers"],
          "X toggles like the sample")
    check(all(h["heading_2"]["is_toggleable"] for h, _ in toggles), "sections are toggles (hide / show)")
    summary = "".join(r["text"]["content"] for r in top[1]["quote"]["rich_text"])
    check(summary.startswith("Published 125 posts (2 of them X Articles) - drawing 107,500 views")
          and "2 unique engagers" in summary, "executive summary")
    hl = "".join(r["text"]["content"] for r in toggles[0][1][0]["bulleted_list_item"]["rich_text"])
    check(hl.startswith("Top post (Nov 10). Post 1") and "42,000 views, 110 likes, 296 bookmarks" in hl,
          "highlight: top post with date, link text and numbers")
    hl2 = "".join(r["text"]["content"] for r in toggles[0][1][1]["bulleted_list_item"]["rich_text"])
    check(hl2.startswith("Runner-up (Nov 17) - X Article. Distribution Machine") and "19 reposts" in hl2,
          "highlight: article runner-up")

    notion = Notion()
    dms = []
    clients = {r["handle"]: r for r in conn.execute("SELECT * FROM clients WHERE handle IN ('alex_t','maxp_t')")}
    items = [(clients["alex_t"], D(2026, 11, 1), D(2026, 11, 30)), (clients["maxp_t"], D(2026, 11, 1), D(2026, 11, 30))]
    lines = reports.run(conn, items, tok="t", call=notion, request=con, profile=profile,
                        dm=lambda users, text: dms.append((users, text)), notes=[])
    check(len(lines) == 2 and all("→ https://notion.so/" in l for l in lines), f"both reports made: {lines}")
    pages = [b for m, p, b in notion.calls if m == "POST" and p == "/pages"]
    check(pages[0]["properties"]["title"]["title"][0]["text"]["content"] == "Client Reports"
          and pages[0]["parent"] == {"type": "workspace", "workspace": True}, "'Client Reports' hub made once")
    alex = pages[1]
    check(alex["properties"]["title"]["title"][0]["text"]["content"] == "Alex Vacca - X Monthly Report · November 2026"
          and alex["icon"]["external"]["url"].endswith("_400x400.jpg") and "1500x500" in alex["cover"]["external"]["url"]
          and alex["parent"]["page_id"] == "page1", "report page: title, photo, banner, under the hub")
    patches = [b for m, p, b in notion.calls if m == "PATCH"]
    check(all(len(b["children"]) <= 100 for b in patches), "never more than 100 blocks per call")
    check(all(depth(b["children"]) <= 3 for b in patches) and depth(alex["children"]) <= 2,
          "nesting stays within Notion's per-request limit")
    rows = sum(len(b["children"]) for b in patches if b["children"] and b["children"][0]["type"] == "table_row") + \
        sum(len(c["table"]["children"]) for b in patches for c in b["children"] if c["type"] == "table")
    check(rows >= 126 + 3 + 3, "long tables appended in chunks (all 125 post rows present)")
    li = pages[2]
    check(li["properties"]["title"]["title"][0]["text"]["content"] == "Max P - LinkedIn Monthly Report · November 2026"
          and li["icon"]["external"]["url"].endswith("_400x400.jpg"), "LinkedIn report page with the profile photo")
    check(len(dms) == 1 and dms[0][0] == ["UOWNER", "UOWNER2"] and dms[0][1].count("•") == 2
          and "Client Reports" in dms[0][1], "owners get one DM with both links")

    ld = reports.li_data(clients["maxp_t"], D(2026, 11, 1), D(2026, 11, 30), tz, con, lambda k, h: None)
    check(len(ld["posts"]) == 3 and ld["totals"]["reactions"] == 60 and ld["engagers"][0]["comments"] == 3
          and ld["followers"] == 14002 and ld["followers_change"] == 2, "LinkedIn numbers (reposts left out)")

    n = len(notion.calls)
    reports.run(conn, items, tok="t", call=notion, request=con, profile=profile,
                dm=lambda users, text: dms.append((users, text)), notes=[])
    check(len(notion.calls) == n and len(dms) == 1, "a report is made once per period (no repeat DM)")

    # schedule: Alex (6th) due 6 Dec at 09:00 IST; console down → nothing, retried next hour
    con.down = True
    at = datetime(2026, 12, 6, 9, 5, tzinfo=tz)
    lines = reports.tick(conn, at, tok="t", call=notion, request=con, profile=profile,
                         dm=lambda users, text: dms.append((users, text)), notes=[])
    check(any("alex_t: failed, will retry" in l for l in lines) and len(dms) == 1, "console down → nothing, no DM")
    con.down = False
    check(reports.tick(conn, at.replace(hour=8), tok="t", call=notion, request=con, profile=profile, notes=[]) == [],
          "nothing before 09:00")
    lines = reports.tick(conn, at.replace(hour=10), tok="t", call=notion, request=con, profile=profile,
                         dm=lambda users, text: dms.append((users, text)), notes=[])
    check(len(lines) == 1 and "6 Nov – 5 Dec 2026" in lines[0] and len(dms) == 2, "next hour: Alex's 6th report")

    # custom requirements: standing (per client) + this request's → extra toggle sections at the end
    secs = reports.md_sections(NL.join(["Sure!", "## 📅 Best weekday", "- **Tuesday**: 3 posts",
                                        "## Top 5 by bookmarks", "1. [Post 2](https://x.com/2)"]))
    check([h["heading_2"]["rich_text"][0]["text"]["content"] for h, _ in secs] == ["📅 Best weekday", "Top 5 by bookmarks"]
          and secs[0][1][0]["type"] == "bulleted_list_item" and secs[1][1][0]["type"] == "numbered_list_item"
          and all(h["heading_2"]["is_toggleable"] for h, _ in secs), "markdown → toggle sections (preamble dropped)")
    check(reports.md_sections("just text")[0][0]["heading_2"]["rich_text"][0]["text"]["content"] == "📌 Custom requirements",
          "no headings → one section")
    conn.execute("UPDATE clients SET report_notes = 'Always add a Top 5 by bookmarks section' WHERE handle = 'alex_t'")
    conn.commit()
    seen = []
    def custom(client, data, start, end, wants):
        seen.append(wants)
        return reports.md_sections(NL.join(["## Top 5 by bookmarks", "- a", "## 📅 Best weekday", "- b"]))
    alex = conn.execute("SELECT * FROM clients WHERE handle = 'alex_t'").fetchone()
    notion2 = Notion()
    r = reports.make(conn, alex, D(2026, 11, 1), D(2026, 11, 30), tok="t", call=notion2, request=con, profile=profile,
                     notes=[], remake=True, instructions="add which weekday did best", custom=custom)
    check(seen == [NL.join(["Always add a Top 5 by bookmarks section", "add which weekday did best"])],"standing + one-off requirements both used")
    heads = [b["children"][0]["heading_2"]["rich_text"][0]["text"]["content"] for m, p, b in notion2.calls
             if m == "PATCH" and b.get("children") and b["children"][0]["type"] == "heading_2"]
    check(heads[-2:] == ["Top 5 by bookmarks", "📅 Best weekday"] and heads[0] == "Highlights", "custom sections after the standard ones")
    check(any(m == "PATCH" and p.startswith("/pages/") and b == {"archived": True} for m, p, b in notion2.calls),
          "remake archives the old page")

    # add a section to an existing report (replaces one with the same title)
    class N3(Notion):
        def __call__(self, method, path, body=None):
            if method == "GET":
                self.calls.append((method, path, body))
                return {"results": [{"id": "h1", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Team notes"}]}},
                                    {"id": "h2", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Highlights"}]}}]}
            return super().__call__(method, path, body)
    n3 = N3()
    reports.add_section(conn, alex, "Team notes", "- signed 2 deals", tok="t", call=n3)
    check(("DELETE", "/blocks/h1", None) in n3.calls and not any(p == "/blocks/h2" for _, p, _ in n3.calls),
          "same-title section replaced, others kept")
    added = [b for m, p, b in n3.calls if m == "PATCH"][0]["children"][0]
    check(added["heading_2"]["rich_text"][0]["text"]["content"] == "Team notes"
          and added["heading_2"]["children"][0]["type"] == "bulleted_list_item", "section appended as a toggle")

    # a request from chat runs in the background and DMs the requester
    rid = conn.execute("""INSERT INTO report_requests(handle, period_start, period_end, instructions, requested_by)
                          VALUES ('alex_t','2026-11-01','2026-11-30','add weekday','UASKER') RETURNING id""").fetchone()["id"]
    conn.commit()
    got, dms2 = [], []
    out = reports.do_request(rid, make_fn=lambda c, cl, s, e, **kw: got.append(kw) or {"url": "https://n/x", "title": "T"},
                             dm=lambda u, t: dms2.append((u, t)))
    st = conn.execute("SELECT status, result FROM report_requests WHERE id = %s", (rid,)).fetchone()
    check(got == [{"remake": True, "instructions": "add weekday"}] and st["status"] == "done"
          and dms2 == [(["UASKER"], "📊 Done: <https://n/x|T> (with your requirements)")], "chat request → made, requester DMed")
    check(reports.do_request(rid, make_fn=lambda *a, **k: 1/0) == f"request {rid}: not queued", "a request runs once")
    conn.execute("DELETE FROM report_requests")

    conn.execute("DELETE FROM clients WHERE handle IN ('alex_t','maxp_t')")
    for t in ("monthly_reports", "report_hub"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    conn.close()
    print("all good")


if __name__ == "__main__":
    main()
