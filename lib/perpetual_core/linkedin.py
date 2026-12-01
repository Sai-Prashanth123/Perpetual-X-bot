"""LinkedIn updates in a client's Slack channel (#li-<handle>): each new post, a daily engagement update and a
Monday summary. Posts come from the scraping console's LinkedIn harvest (GET /harvest/posts); nothing is
scraped here. Only clients with platform='linkedin' and li_updates on get them (client_li_updates turns it on).

    python -m perpetual_core.jobs li-updates      # cron, every 2 hours
"""

import html
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import ledger

NEW_WINDOW = timedelta(days=3)          # only announce posts this recent (older ones were before we watched)
DAILY_HOUR = 10                         # daily / Monday update at or after 10:00 agency time
PAGES, PAGE = 3, 100


# ---------------------------------------------------------------- data

def vanity(client):
    m = re.search(r"linkedin\.com/(?:in|company)/([^/?#]+)", client.get("linkedin_url") or "")
    return (m.group(1) if m else client["handle"]).lower()


def fetch(client, request=None):
    """The client's own posts from the console's LinkedIn harvest (newest first)."""
    if request is None:
        from . import console
        request = console._request
    me, out, seen = vanity(client), [], set()
    q = client.get("display_name") or client["handle"]
    for page in range(PAGES):
        r = request("GET", "/harvest/posts", params={"q": q, "limit": PAGE, "offset": page * PAGE}) or {}
        items = r.get("items") or []
        for i in items:
            if (i.get("author_handle") or "").lower() == me and i.get("activity_id") not in seen:
                seen.add(i["activity_id"])
                out.append(i)
        if len(items) < PAGE:
            break
    return out


def _ts(v):
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None


def refresh(conn, client, request=None):
    """Store / update the client's posts. On the very first run they're marked announced (no flood of old
    posts). Returns the number of posts seen."""
    posts = fetch(client, request)
    first = not conn.execute("SELECT 1 FROM li_posts WHERE handle = %s LIMIT 1", (client["handle"],)).fetchone()
    for p in posts:
        conn.execute(
            """INSERT INTO li_posts(activity_id, handle, url, posted_at, headline, text, is_repost, reactions,
                                    comments, followers, top_comments, announced_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb, CASE WHEN %s THEN now() END)
               ON CONFLICT (activity_id) DO UPDATE SET reactions = EXCLUDED.reactions, comments = EXCLUDED.comments,
                   followers = coalesce(EXCLUDED.followers, li_posts.followers),
                   top_comments = EXCLUDED.top_comments, headline = EXCLUDED.headline, text = EXCLUDED.text""",
            (p["activity_id"], client["handle"], p.get("url"), _ts(p.get("posted_at")), p.get("headline"),
             p.get("text"), bool(p.get("is_repost")), int(p.get("reaction_count") or 0),
             int(p.get("comment_count") or 0), p.get("author_followers"),
             json.dumps([{"name": c.get("author_name"), "text": c.get("text"), "reactions": c.get("reaction_count")}
                         for c in (p.get("comments") or [])[:3]]), first))
    conn.commit()
    return len(posts)


# ---------------------------------------------------------------- formatting

def plain(text, n=None):
    """LinkedIn's HTML → Slack-safe plain text (link labels kept)."""
    t = re.sub(r"<a\b[^>]*>(.*?)</a>", r"\1", text or "", flags=re.S)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if n and len(t) > n:
        t = t[:n].rsplit(" ", 1)[0] + "…"
    return t


def _day(d, tz):
    d = d.astimezone(tz)
    return f"{d.day} {d:%b}"


def _first(client):
    return (client.get("display_name") or client["handle"]).split()[0]


def _title(p):
    return plain(p["headline"] or p["text"], 90).split("\n")[0]


def new_post_text(client, p, tz):
    kind = "♻️ Repost" if p["is_repost"] else "🆕 New LinkedIn post"
    return (f"{kind} by {_first(client)} · {_day(p['posted_at'], tz)}\n"
            f">{plain(p['text'] or p['headline'], 300).replace(chr(10), chr(10) + '>')}\n"
            f"👍 {p['reactions']} · 💬 {p['comments']} · <{p['url']}|Open on LinkedIn>")


def _delta(now, before):
    return f" (+{now - before})" if before is not None and now > before else ""


def daily_text(client, posts, last, tz):
    if not posts:
        when = f" (last: {_day(last['posted_at'], tz)})" if last else ""
        return f"📊 {_first(client)}'s LinkedIn: no new posts in the last 7 days{when}."
    lines = [f"📊 *{_first(client)}'s LinkedIn, last 7 days* ({len(posts)} post{'s' if len(posts) != 1 else ''})"]
    for p in posts:
        lines.append(f"• {_day(p['posted_at'], tz)} · <{p['url']}|{_title(p)}> · "
                     f"👍 {p['reactions']}{_delta(p['reactions'], p['day_reactions'])} · "
                     f"💬 {p['comments']}{_delta(p['comments'], p['day_comments'])}")
    best = max(posts, key=lambda p: (p["reactions"] + 2 * p["comments"]))
    top = next((c for c in (best["top_comments"] or []) if (c.get("text") or "").strip()), None)
    if top:
        lines.append(f"💬 Top comment on the best post, {top.get('name') or 'someone'}: "
                     f"_{plain(top['text'], 200)}_")
    return "\n".join(lines)


def weekly_text(client, week, before, followers, tz):
    """week = posts of the last 7 days, before = posts of the 4 weeks before that."""
    name = _first(client)
    head = f"🗓️ *{name}'s LinkedIn week*"
    if not week:
        return head + f"\nNo posts this week (4 weeks before: {len(before)} posts)."
    r = sum(p["reactions"] for p in week)
    c = sum(p["comments"] for p in week)
    avg_before = (sum(p["reactions"] for p in before) / len(before)) if before else None
    best = max(week, key=lambda p: (p["reactions"] + 2 * p["comments"]))
    lines = [head,
             f"• Posts: {len(week)} (avg {len(before) / 4:.1f}/week the 4 weeks before)",
             f"• Reactions: {r} · Comments: {c} · avg {r / len(week):.0f} reactions per post"
             + (f" (before: {avg_before:.0f})" if avg_before is not None else ""),
             f"• Best: <{best['url']}|{_title(best)}> · 👍 {best['reactions']} · 💬 {best['comments']}"]
    if followers:
        now, ago = followers
        lines.append(f"• Followers: {now:,}" + (f" ({now - ago:+,} this week)" if ago else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- posting

def _post(slack, channel, text):
    r = slack("chat.postMessage", channel=channel, text=text, unfurl_links=False, unfurl_media=False)
    from . import slackui
    slackui.remember_post(channel, text, (r or {}).get("ts"))


def announce_new(conn, client, slack, tz, now):
    rows = conn.execute("""SELECT * FROM li_posts WHERE handle = %s AND announced_at IS NULL AND posted_at >= %s
                           ORDER BY posted_at""", (client["handle"], now - NEW_WINDOW)).fetchall()
    for p in rows:
        _post(slack, client["slack_channel"], new_post_text(client, p, tz))
        conn.execute("UPDATE li_posts SET announced_at = now() WHERE activity_id = %s", (p["activity_id"],))
        conn.commit()
    # older unannounced ones (harvested late) are never announced
    conn.execute("UPDATE li_posts SET announced_at = now() WHERE handle = %s AND announced_at IS NULL", (client["handle"],))
    conn.commit()
    return len(rows)


def daily(conn, client, slack, tz, now):
    week = conn.execute("""SELECT * FROM li_posts WHERE handle = %s AND posted_at >= %s ORDER BY posted_at DESC""",
                        (client["handle"], now - timedelta(days=7))).fetchall()
    last = conn.execute("SELECT * FROM li_posts WHERE handle = %s ORDER BY posted_at DESC LIMIT 1",
                        (client["handle"],)).fetchone()
    _post(slack, client["slack_channel"], daily_text(client, week, last, tz))
    conn.execute("UPDATE li_posts SET day_reactions = reactions, day_comments = comments WHERE handle = %s",
                 (client["handle"],))
    conn.commit()


def weekly(conn, client, slack, tz, now):
    h = client["handle"]
    week = conn.execute("SELECT * FROM li_posts WHERE handle = %s AND posted_at >= %s", (h, now - timedelta(days=7))).fetchall()
    before = conn.execute("SELECT * FROM li_posts WHERE handle = %s AND posted_at >= %s AND posted_at < %s",
                          (h, now - timedelta(days=35), now - timedelta(days=7))).fetchall()
    f_now = conn.execute("SELECT followers FROM li_posts WHERE handle = %s AND followers IS NOT NULL "
                         "ORDER BY posted_at DESC LIMIT 1", (h,)).fetchone()
    f_ago = conn.execute("SELECT followers FROM li_posts WHERE handle = %s AND followers IS NOT NULL AND posted_at < %s "
                         "ORDER BY posted_at DESC LIMIT 1", (h, now - timedelta(days=7))).fetchone()
    followers = (f_now["followers"], f_ago and f_ago["followers"]) if f_now else None
    _post(slack, client["slack_channel"], weekly_text(client, week, before, followers, tz))
    conn.execute("UPDATE li_posts SET day_reactions = reactions, day_comments = comments WHERE handle = %s", (h,))
    conn.commit()


def watched(conn):
    return conn.execute("""SELECT * FROM clients WHERE active AND platform = 'linkedin' AND li_updates
                           AND slack_channel IS NOT NULL ORDER BY handle""").fetchall()


def tick(conn, now=None, slack=None, request=None):
    """New posts → the channel; once a day from 10:00 the daily update (Mondays: the weekly summary)."""
    from . import slackui, standup
    slack = slack or slackui.slack
    tz = ZoneInfo(standup.config(conn)["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    out = []
    for c in watched(conn):
        try:
            refresh(conn, c, request)
        except Exception as e:  # noqa: BLE001 — console down: nothing posted; the next run tries again
            conn.rollback()
            out.append(f"{c['handle']}: couldn't read LinkedIn posts, skipped: {str(e)[:120]}")
            continue          # never a daily "no posts" update built from data we couldn't read
        n = announce_new(conn, c, slack, tz, now)
        if n:
            out.append(f"{c['handle']}: {n} new post(s)")
        if not conn.execute("SELECT 1 FROM li_posts WHERE handle = %s LIMIT 1", (c["handle"],)).fetchone():
            out.append(f"{c['handle']}: no LinkedIn posts harvested yet, skipped")
            continue
        if now.hour >= DAILY_HOUR:
            got = conn.execute("""INSERT INTO li_runs(handle, day) VALUES (%s,%s) ON CONFLICT DO NOTHING
                                  RETURNING handle""", (c["handle"], now.date())).fetchone()
            conn.commit()
            if got:
                (weekly if now.weekday() == 0 else daily)(conn, c, slack, tz, now)
                out.append(f"{c['handle']}: {'weekly' if now.weekday() == 0 else 'daily'} update")
    return out


# ---------------------------------------------------------------- tools

def _find(conn, who):
    w = (who or "").strip().lstrip("@").lower()
    return conn.execute("""SELECT * FROM clients WHERE platform = 'linkedin' AND active AND
                           (lower(handle) = %s OR lower(display_name) = %s OR lower(split_part(display_name,' ',1)) = %s)
                           ORDER BY handle LIMIT 1""", (w, w, w)).fetchone()


def _ok(**d):
    return json.dumps({"success": True, **d}, ensure_ascii=False, default=str)


def _err(e):
    return json.dumps({"success": False, "error": str(e)})


def linkedin_posts(params, **_):
    conn = ledger.connect()
    try:
        c = _find(conn, params.get("client"))
        if not c:
            return _err(f"no LinkedIn client {params.get('client')!r}")
        try:
            refresh(conn, c)
        except Exception:  # noqa: BLE001 — console down: answer from what's stored
            conn.rollback()
        days = min(int(params.get("days") or 30), 365)
        rows = conn.execute("""SELECT url, posted_at, headline, text, is_repost, reactions, comments, followers,
                                      top_comments FROM li_posts WHERE handle = %s AND posted_at >= now() - %s * interval '1 day'
                               ORDER BY posted_at DESC""", (c["handle"], days)).fetchall()
        return _ok(client=c["display_name"], posts=[{**r, "text": plain(r["text"], 600)} for r in rows],
                   note="Counts are as of the console's last LinkedIn harvest.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def client_li_updates(params, **_):
    from . import connections, guard
    if connections.current_user() not in guard.owners():
        return _err("only the agency owners can turn LinkedIn updates on or off")
    conn = ledger.connect()
    try:
        c = _find(conn, params.get("client"))
        if not c:
            return _err(f"no LinkedIn client {params.get('client')!r}")
        if not c["slack_channel"]:
            return _err(f"{c['display_name']} has no Slack channel yet (client_channels creates one)")
        on = bool(params.get("on", True))
        conn.execute("UPDATE clients SET li_updates = %s WHERE handle = %s", (on, c["handle"]))
        conn.commit()
        return _ok(client=c["display_name"], li_updates=on, channel=c["slack_channel"],
                   note="Takes effect at the next 2-hourly run. For the bot to also answer in that channel, "
                        "run apply_changes (it restarts the bot).")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


_S = {"type": "string"}
TOOLS = [
    ("linkedin_posts", linkedin_posts,
     "A LinkedIn client's recent posts with reactions, comments, followers and top comments (from the "
     "console's LinkedIn harvest). Use for 'how did Gil's last post do?', 'what did he post this week?'.",
     {"client": {**_S, "description": "Client handle or name, e.g. gilallouche or Gil."},
      "days": {"type": "integer", "description": "How far back (default 30)."}}, ["client"]),
    ("client_li_updates", client_li_updates,
     "Owners: turn a LinkedIn client's channel updates on/off (each new post, a daily engagement update at "
     "10:00, a weekly summary on Mondays).",
     {"client": _S, "on": {"type": "boolean"}}, ["client"]),
]


def register(ctx, toolset="linkedin"):
    for name, fn, description, props, required in TOOLS:
        ctx.register_tool(name=name, toolset=toolset, handler=fn,
                          schema={"name": name, "description": description,
                                  "parameters": {"type": "object", "properties": props, "required": required}})
