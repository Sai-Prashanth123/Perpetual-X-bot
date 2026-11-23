"""Offline tests: the team's daily Slack List, check-in, EOD and the intro (fake Slack API).

    DATABASE_URL=postgresql://... uv run --no-project --with "psycopg[binary]" --with tzdata tests/test_lists.py
"""

import os
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.update(HQ_SLACK_CHANNEL="CHQ", OWNER_SLACK_IDS="UOWNER")

from perpetual_core import ledger, lists, notify, slackui, standup, tasks  # noqa: E402

PEOPLE = [
    {"id": "UOWNER", "name": "prashanth", "real_name": "Sai Prashanth", "display_name": "Prashanth", "email": ""},
    {"id": "USHR", "name": "shravya", "real_name": "Shravya", "display_name": "Shravya", "email": ""},
    {"id": "UTOAN", "name": "info", "real_name": "Toan Truong", "display_name": "", "email": ""},
]
slackui.people = lambda: PEOPLE
slackui.person_name = lambda uid: next((p["real_name"] for p in PEOPLE if p["id"] == uid), uid)
DMS = []
notify.dm = lambda ids, text: DMS.append((list(ids), text)) or len(ids)


class FakeSlack:
    def __init__(self):
        self.calls, self.items, self.n, self.lists, self.fail_bulk = [], {}, 0, 0, False

    def __call__(self, method, **kw):
        self.calls.append((method, kw))
        if method == "slackLists.create":
            assert kw["todo_mode"] is True and kw["name"]
            self.lists += 1
            return {"ok": True, "list_id": f"FLIST{self.lists}", "list_metadata": {"schema": [
                {"key": "name", "name": "Name", "is_primary_column": True, "type": "text", "id": "ColName"},
                {"key": "todo_completed", "type": "todo_completed", "id": "Col00"},
                {"key": "todo_assignee", "type": "todo_assignee", "id": "Col01"},
                {"key": "todo_due_date", "type": "todo_due_date", "id": "Col02"}]}}
        if method == "files.info":
            return {"ok": True, "file": {"permalink": "https://tp.slack.com/lists/T1/FLIST1"}}
        if method == "slackLists.access.set":
            assert len(kw.get("user_ids") or kw.get("channel_ids")) == 1, "Slack rejects several ids at once"
            if self.fail_bulk and kw.get("user_ids") == ["USHR"]:
                raise slackui.SlackError("slackLists.access.set: internal_error")
            return {"ok": True}
        if method == "slackLists.items.create":
            self.n += 1
            rid = f"Rec{self.n}"
            f = {x["column_id"]: x for x in kw["initial_fields"]}
            self.items[rid] = {"id": rid, "list": kw["list_id"], "fields": [
                {"column_id": "ColName", "text": f["ColName"]["rich_text"][0]["elements"][0]["elements"][0]["text"]},
                {"column_id": "Col00", "checkbox": False},
                {"column_id": "Col01", "user": (f.get("Col01") or {}).get("user", [])},
                {"column_id": "Col02", "date": (f.get("Col02") or {}).get("date", [])}]}
            return {"ok": True, "item": {"id": rid}}
        if method == "slackLists.items.update":
            for c in kw["cells"]:
                for fld in self.items[c["row_id"]]["fields"]:
                    if fld["column_id"] == c["column_id"]:
                        for k in ("checkbox", "user"):
                            if k in c:
                                fld[k] = c[k]
            return {"ok": True}
        if method == "slackLists.items.list":
            return {"ok": True, "items": [i for i in self.items.values() if i.get("list", kw["list_id"]) == kw["list_id"]],
                    "response_metadata": {"next_cursor": ""}}
        return {"ok": True}


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")
    print(f"ok   {msg}")


def main():
    fake = FakeSlack()
    slackui.slack = fake
    conn = ledger.connect()
    ledger.ensure_schema(conn)
    conn.execute("DELETE FROM team_tasks WHERE list_id LIKE 'FLIST%%' OR status = ANY(%s)", (list(tasks.OPEN),))
    for t in ("standup_config", "standup_runs", "standup_answers", "daily_lists", "pending_lists"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    standup.update_config(conn, members=["UOWNER", "USHR"], excluded=[])
    tag = uuid.uuid4().hex[:6]
    day = date.today()
    check(lists.list_name(date(2026, 11, 3)) == "3-11-2026", "list named like the team's (3-11-2026)")

    added, _ = tasks.add(conn, [{"title": f"Write Q4 plan {tag}", "owner": "Shravya", "due": "today"}],
                         created_by="UOWNER", people=PEOPLE)
    create = [c for c in fake.calls if c[0] == "slackLists.create"]
    check(len(create) == 1, "today's List created on first task")
    share = [c for c in fake.calls if c[0] == "slackLists.access.set"]
    check([c[1].get("user_ids") or c[1].get("channel_ids") for c in share] == [["UOWNER"], ["USHR"], ["CHQ"]]
          and all(c[1]["access_level"] == "write" for c in share), "List shared (write) with each member + team channel, not Toan")
    item = fake.items["Rec1"]
    check(item["fields"][0]["text"].startswith("Write Q4 plan") and item["fields"][2]["user"] == ["USHR"]
          and item["fields"][3]["date"] == [day.isoformat()], "task row has name, assignee, due date")
    tasks.add(conn, [{"title": f"Second {tag}", "owner": "Sai"}], created_by="UOWNER", people=PEOPLE)
    check(len([c for c in fake.calls if c[0] == "slackLists.create"]) == 1, "same List reused all day")

    tasks.update(conn, added[0]["code"], by="USHR", status="done")
    check(fake.items["Rec1"]["fields"][1]["checkbox"] is True, "done in chat ticks the List box")

    # someone ticks the second task in Slack, and adds a row by hand
    fake.items["Rec2"]["fields"][1]["checkbox"] = True
    fake.items["RecHand"] = {"id": "RecHand", "list": "FLIST1", "created_by": "USHR", "fields": [
        {"column_id": "ColName", "text": f"Hand-added {tag}"}, {"column_id": "Col00", "checkbox": False},
        {"column_id": "Col01", "user": ["USHR"]}, {"column_id": "Col02", "date": [day.isoformat()]}]}
    res = lists.sync(conn, day)
    check(len(res["done"]) == 1 and len(res["added"]) == 1, "List sync: ticked → done, hand row → task")
    hand = conn.execute("SELECT * FROM team_tasks WHERE title = %s", (f"Hand-added {tag}",)).fetchone()
    check(hand and hand["owner_slack"] == "USHR" and hand["source"] == "list", "hand-added row owned + sourced")
    check(lists.sync(conn, day) == {"done": [], "added": []}, "sync is idempotent")

    # blocked → owners told
    DMS.clear()
    tasks.update(conn, tasks.code(hand), by="USHR", status="blocked", note="need analytics access")
    check(DMS and DMS[0][0] == ["UOWNER"] and "blocked" in DMS[0][1] and "analytics" in DMS[0][1], "blocker DMs Sai")

    # check-in and EOD timing (Asia/Kolkata)
    IST = ZoneInfo("Asia/Kolkata")
    DMS.clear()
    t = datetime(day.year, day.month, day.day, 15, 2, tzinfo=IST)
    conn.execute("DELETE FROM standup_runs WHERE day = %s", (day,))
    conn.commit()
    standup.config(conn)
    did = standup.tick(conn, t, PEOPLE) if standup.is_day(standup.config(conn), day) else "checkin"
    if standup.is_day(standup.config(conn), day):
        check(did == "checkin" and any("check-in" in d[1] for d in DMS), "15:00 check-in DMs people with open tasks")
        DMS.clear()
        standup.tick(conn, t.replace(hour=20, minute=20), PEOPLE)
        check(any("End of day" in d[1] for d in DMS), "20:15 EOD DM")
    DMS.clear()
    check(standup.send_intro(conn, PEOPLE) == 2 and "Agency Bot" in DMS[0][1], "intro to the 2 team members")
    check(standup.send_intro(conn, PEOPLE) == 0, "intro only once")

    # ---- next day: everyone's open tasks carry over to the new List; done ones don't
    from datetime import timedelta
    nxt = day + timedelta(days=1)
    conn.execute("UPDATE team_tasks SET status = 'open' WHERE title = %s", (f"Hand-added {tag}",))
    conn.commit()
    tasks.add(conn, [{"title": f"Undated {tag}", "owner": "Shravya"}], created_by="UOWNER", people=PEOPLE)
    fake.fail_bulk = True
    n = lists.fill(conn, nxt, ["UOWNER", "USHR"])
    new = lists.get_daily(conn, nxt)
    on_new = [i for i in fake.items.values() if i.get("list") == new["list_id"]]
    names = [i["fields"][0]["text"] for i in on_new]
    check(n == 2 and len(on_new) == 2, "next day's List gets all open tasks (not the done ones)")
    check(any(x.startswith(f"Hand-added {tag} (from ") for x in names), "pending task marked '(from d-m)'")
    check(lists.fill(conn, nxt, ["UOWNER", "USHR"]) == 0, "fill is idempotent")
    singles = [c for c in fake.calls if c[0] == "slackLists.access.set" and c[1].get("list_id") == new["list_id"]]
    check({tuple(c[1].get("user_ids") or c[1].get("channel_ids")) for c in singles} >= {("UOWNER",), ("USHR",), ("CHQ",)},
          "shared person by person + team channel")
    check(all(c[1]["access_level"] == "write" for c in singles), "write access, not view")
    check(new["share_error"] and not new["shared_at"], "share error recorded, retried next tick")
    fake.fail_bulk = False
    lists.ensure_daily(conn, nxt, ["UOWNER", "USHR"])
    check(lists.get_daily(conn, nxt)["shared_at"], "retry succeeds → shared")
    t2 = conn.execute("SELECT * FROM team_tasks WHERE title = %s", (f"Hand-added {tag}",)).fetchone()
    tasks.update(conn, tasks.code(t2), by="USHR", status="done")
    check(fake.items[t2["list_item_id"]]["fields"][1]["checkbox"] is True, "done ticks the box on the new List")

    # ---- older than a week: this week's "Pending over 1 week" List, a new one each Monday
    old, _ = tasks.add(conn, [{"title": f"Old job {tag}", "owner": "Shravya"}], created_by="UOWNER", people=PEOPLE)
    conn.execute("UPDATE team_tasks SET created_at = %s WHERE title = %s",
                 (datetime(nxt.year, nxt.month, nxt.day, 9, tzinfo=IST) - timedelta(days=10), f"Old job {tag}"))
    conn.commit()
    lists.fill(conn, nxt, ["UOWNER", "USHR"])
    monday = lists.week_start(nxt)
    pend = lists.get_pending(conn, monday)
    names = [c[1]["name"] for c in fake.calls if c[0] == "slackLists.create"]
    check(pend and lists.pending_name(monday) in names and lists.pending_name(monday).startswith("Pending over 1 week"),
          "a task older than 7 days gets this week's 'Pending over 1 week' List")
    o = conn.execute("SELECT * FROM team_tasks WHERE title = %s", (f"Old job {tag}",)).fetchone()
    check(o["list_id"] == pend["list_id"] and fake.items[o["list_item_id"]]["fields"][0]["text"].startswith(f"Old job {tag} (from "),
          "it sits on the weekly List, marked with the day it was given")
    young = conn.execute("SELECT * FROM team_tasks WHERE title = %s", (f"Undated {tag}",)).fetchone()
    check(young["list_id"] == lists.get_daily(conn, nxt)["list_id"], "tasks younger than a week stay on the daily List")
    check(lists.fill(conn, nxt, ["UOWNER", "USHR"]) == 0, "weekly List fill is idempotent")
    fake.items[o["list_item_id"]]["fields"][1]["checkbox"] = True
    check(tasks.code(o) in lists.sync(conn, nxt)["done"], "ticking it on the weekly List marks it done")
    conn.execute("UPDATE team_tasks SET status = 'open', done_at = NULL WHERE id = %s", (o["id"],))
    conn.commit()
    nmon = monday + timedelta(days=7)
    lists.fill(conn, nmon, ["UOWNER", "USHR"])
    p2 = lists.get_pending(conn, nmon)
    o = conn.execute("SELECT * FROM team_tasks WHERE id = %s", (o["id"],)).fetchone()
    check(p2 and p2["list_id"] != pend["list_id"] and o["list_id"] == p2["list_id"],
          "next Monday: a new, separate weekly List with everything still pending")

    # ---- no assignee: open for anyone
    DMS.clear()
    free, _ = tasks.add(conn, [{"title": f"Run the ads {tag}", "owner": "nobody"}], created_by="UOWNER", people=PEOPLE)
    f = conn.execute("SELECT * FROM team_tasks WHERE title = %s", (f"Run the ads {tag}",)).fetchone()
    check(f["owner_slack"] is None and not DMS and fake.items[f["list_item_id"]]["fields"][2]["user"] == [],
          "owner 'nobody' → open task, no assignee, nobody DMed")
    check("anyone can take it" in tasks.line(f), "task line says it's open for anyone")
    tasks.update(conn, tasks.code(f), by="UOWNER", owner="Shravya", people=PEOPLE)
    f = conn.execute("SELECT * FROM team_tasks WHERE id = %s", (f["id"],)).fetchone()
    check(fake.items[f["list_item_id"]]["fields"][2]["user"] == ["USHR"], "giving it to someone sets the List assignee")
    tasks.update(conn, tasks.code(f), by="UOWNER", owner="unassigned", people=PEOPLE)
    f = conn.execute("SELECT * FROM team_tasks WHERE id = %s", (f["id"],)).fetchone()
    check(f["owner_slack"] is None and f["owner_name"] is None and fake.items[f["list_item_id"]]["fields"][2]["user"] == [],
          "'remove the assignee' clears the owner and the List's Assignee")
    fake.items[f["list_item_id"]]["fields"][2]["user"] = ["UOWNER"]
    lists.sync(conn, lists.by_id(conn, f["list_id"])["day"])
    f = conn.execute("SELECT * FROM team_tasks WHERE id = %s", (f["id"],)).fetchone()
    check(f["owner_slack"] == "UOWNER", "assignee set by hand in Slack syncs back")

    conn.execute("DELETE FROM team_tasks WHERE title LIKE %s", (f"%{tag}",))
    for t in ("standup_config", "standup_runs", "standup_answers", "daily_lists", "pending_lists"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    conn.close()
    print("all good")


if __name__ == "__main__":
    main()
