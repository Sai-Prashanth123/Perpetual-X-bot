"""Offline tests: LinkedIn updates in a client's #li- channel (fake console + fake Slack).

    DATABASE_URL=postgresql://... uv run --no-project --with "psycopg[binary]" --with tzdata tests/test_linkedin.py
"""

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.update(HQ_SLACK_CHANNEL="CHQ", OWNER_SLACK_IDS="UOWNER")

from perpetual_core import ledger, linkedin, slackui, standup  # noqa: E402

slackui.remember_post = lambda *a, **k: None
IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=IST)            # a Tuesday


def post(aid, when, reactions=0, comments=0, author="gilallouche", followers=37000):
    return {"activity_id": aid, "url": f"https://www.linkedin.com/posts/{author}_x-activity-{aid}",
            "author_name": "Gil Allouche", "author_handle": author, "author_followers": followers,
            "posted_at": when.isoformat(), "headline": f"Post {aid} headline",
            "text": f'Post {aid} <a class="link" href="https://x">deed.page</a> &amp; more',
            "reaction_count": reactions, "comment_count": comments, "is_repost": False,
            "comments": [{"author_name": "Stefan", "text": "Love it", "reaction_count": 1}]}


class Console:
    def __init__(self, items):
        self.items, self.calls = items, []

    def __call__(self, method, path, params=None, **_):
        self.calls.append((method, path, params))
        assert path == "/harvest/posts"
        off, lim = params["offset"], params["limit"]
        return {"total": len(self.items), "items": self.items[off:off + lim]}


class Slack:
    def __init__(self):
        self.posts = []

    def __call__(self, method, **kw):
        assert method == "chat.postMessage"
        self.posts.append(kw)
        return {"ok": True, "ts": str(len(self.posts))}


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    print(f"ok   {msg}")


def main():
    conn = ledger.connect()
    ledger.ensure_schema(conn)
    for t in ("li_posts", "li_runs"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("DELETE FROM clients WHERE handle IN ('gil_t', 'max_t')")
    conn.execute("""INSERT INTO clients(handle, display_name, slack_channel, platform, linkedin_url, li_updates)
                    VALUES ('gil_t','Gil Allouche','CGIL','linkedin','https://www.linkedin.com/in/gilallouche/', true),
                           ('max_t','Max P','CMAX','linkedin','https://www.linkedin.com/in/maxp/', false)""")
    conn.commit()
    standup.update_config(conn, timezone="Asia/Kolkata")

    old = [post("1", NOW - timedelta(days=20), 10, 2), post("2", NOW - timedelta(days=2), 4, 1),
           post("9", NOW - timedelta(days=1), 50, 5, author="chrischow91")]
    console, slack = Console(old), Slack()
    linkedin.tick(conn, NOW, slack, console)
    check(slack.posts == [], "first run (before 10:00) is silent: old posts aren't dumped into the channel")
    check(conn.execute("SELECT count(*) n FROM li_posts").fetchone()["n"] == 2, "other authors' posts ignored")
    check(all(p[2]["q"] == "Gil Allouche" for p in console.calls), "only Gil (Max's updates are off)")

    console.items = [post("3", NOW - timedelta(hours=3), 1, 0)] + old
    linkedin.tick(conn, NOW + timedelta(minutes=20), slack, console)
    check(len(slack.posts) == 1 and slack.posts[0]["channel"] == "CGIL", "a new post is announced in #li-gilallouche")
    t = slack.posts[0]["text"]
    check("New LinkedIn post by Gil" in t and "deed.page &amp; more" in t and "<a " not in t and "activity-3" in t,
          "announcement: preview without HTML, counts and link")
    linkedin.tick(conn, NOW + timedelta(minutes=40), slack, console)
    check(len(slack.posts) == 1, "announced only once")

    # 10:00 → the daily update, with what changed since the last one
    console.items = [post("3", NOW - timedelta(hours=3), 7, 2), post("2", NOW - timedelta(days=2), 4, 1)] + old[:1]
    ten = NOW.replace(hour=10)
    linkedin.tick(conn, ten, slack, console)
    check(len(slack.posts) == 2 and "last 7 days" in slack.posts[1]["text"] and "👍 7" in slack.posts[1]["text"],
          "10:00: daily engagement update")
    check("Top comment" in slack.posts[1]["text"], "daily update shows the top comment")
    linkedin.tick(conn, ten.replace(hour=12), slack, console)
    check(len(slack.posts) == 2, "daily update once a day")
    console.items[0] = post("3", NOW - timedelta(hours=3), 12, 3)
    linkedin.tick(conn, ten + timedelta(days=1), slack, console)
    check("👍 12 (+5)" in slack.posts[-1]["text"] and "💬 3 (+1)" in slack.posts[-1]["text"],
          "next day: growth since yesterday shown")

    # Monday → the weekly summary instead
    monday = ten + timedelta(days=6)
    check(monday.weekday() == 0, "test date is a Monday")
    linkedin.tick(conn, monday, slack, console)
    check("LinkedIn week" in slack.posts[-1]["text"] and "Best:" in slack.posts[-1]["text"]
          and "Followers:" in slack.posts[-1]["text"], "Monday: weekly summary (posts, best post, followers)")

    # console down → nothing posted, and the day's update isn't used up
    class Down:
        def __call__(self, *a, **k):
            raise RuntimeError("console GET /harvest/posts -> HTTP 502")
    n = len(slack.posts)
    linkedin.tick(conn, monday + timedelta(days=1), slack, Down())
    check(len(slack.posts) == n, "console down → no misleading 'no posts' update")
    linkedin.tick(conn, monday + timedelta(days=1, hours=2), slack, console)
    check(len(slack.posts) == n + 1 and "last 7 days" in slack.posts[-1]["text"], "next run after it's back: the daily update")

    # turned off → nothing
    conn.execute("UPDATE clients SET li_updates = false WHERE handle = 'gil_t'")
    conn.commit()
    n = len(slack.posts)
    console.items = [post("4", monday - timedelta(hours=1), 1)] + console.items
    linkedin.tick(conn, monday + timedelta(days=1), slack, console)
    check(len(slack.posts) == n, "updates off → nothing posted")
    check(linkedin.vanity({"handle": "x", "linkedin_url": "https://www.linkedin.com/in/gilallouche/"}) == "gilallouche",
          "LinkedIn handle read from the profile URL")

    conn.execute("DELETE FROM clients WHERE handle IN ('gil_t', 'max_t')")
    for t in ("li_posts", "li_runs"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    conn.close()
    print("all good")


if __name__ == "__main__":
    main()
