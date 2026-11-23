"""Team tasks: who owns what, by when. Created from chat ("add a task for Shravya: …"), from
meetings (Read AI action items), and later from standups. Codes are TASK-<n>.

Owners are Slack members, matched by email (meeting participants) or name. Each owner is DMed
once per batch of new tasks, and once a morning about what's due or overdue (model-free job).
"""

import json
import re
from datetime import date, datetime, timedelta

from . import ledger, notify

STATUSES = ("open", "doing", "blocked", "done", "dropped")
OPEN = ("open", "doing", "blocked")


def code(row_or_id):
    return f"TASK-{row_or_id['id'] if isinstance(row_or_id, dict) else row_or_id}"


def parse_code(c):
    m = re.search(r"(\d+)", str(c or ""))
    if not m:
        raise ValueError(f"not a task code: {c!r} (looks like TASK-12)")
    return int(m.group(1))


def parse_due(v, today=None):
    """'2026-11-05', 'today', 'tomorrow', 'friday', 'in 3 days' -> date (None if empty)."""
    if not v:
        return None
    today = today or date.today()
    s = str(v).strip().lower()
    if s == "today":
        return today
    if s == "tomorrow":
        return today + timedelta(days=1)
    m = re.fullmatch(r"in (\d+) days?", s)
    if m:
        return today + timedelta(days=int(m.group(1)))
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    if s in days:
        return today + timedelta(days=(days.index(s) - today.weekday()) % 7 or 7)
    return datetime.fromisoformat(s[:10]).date()


# ---------------------------------------------------------------- owners

NOBODY = {"nobody", "none", "no one", "noone", "unassigned", "anyone", "anybody", "open", "-", "null"}


def is_nobody(who):
    """owner = 'nobody' / 'unassigned' / 'anyone': an open task with no assignee, anyone can pick it up."""
    return str(who or "").strip().lower().strip("'\".") in NOBODY


def resolve_owner(who, people=None):
    """(slack_id, display_name, problem). Matches an email, a member id, or a unique name."""
    from . import slackui
    if not who:
        return None, None, None
    w = str(who).strip()
    everyone = people if people is not None else slackui.people()
    if "@" in w and "." in w.split("@")[-1]:
        for p in everyone:
            if (p.get("email") or "").lower() == w.lower():
                return p["id"], p["real_name"] or p["display_name"] or p["name"], None
        return None, w, f"no Slack member with email {w}"
    exact_id = next((p for p in everyone if p["id"] == w.lstrip("<@").rstrip(">")), None)
    if exact_id:
        return exact_id["id"], exact_id["real_name"] or exact_id["display_name"] or exact_id["name"], None
    if re.fullmatch(r"U[A-Z0-9]{6,}", w.lstrip("<@").rstrip(">")):
        uid = w.lstrip("<@").rstrip(">")
        p = next((p for p in everyone if p["id"] == uid), None)
        return uid, (p and (p["real_name"] or p["name"])) or uid, None
    q = w.lstrip("@").lower()
    exact = [p for p in everyone if q in ((p.get("name") or "").lower(), p["real_name"].lower(),
                                          p["display_name"].lower(), p["real_name"].lower().split(" ")[0])]
    if len(exact) == 1:
        p = exact[0]
        return p["id"], p["real_name"] or p["display_name"] or p["name"], None
    partial = exact or [p for p in everyone if q in p["real_name"].lower() or q in (p.get("name") or "").lower()]
    if len(partial) == 1:
        p = partial[0]
        return p["id"], p["real_name"] or p["display_name"] or p["name"], None
    if partial:
        return None, w, "several people match: " + ", ".join(p["real_name"] or p["name"] for p in partial[:5])
    return None, w, f"nobody in Slack matches {w!r}"


# ---------------------------------------------------------------- a whole message → tasks

# Attachment notes Hermes puts into the message ("[The user sent a document: 'brief.pdf'. It is saved at: /x]")
_ATTACH = re.compile(r"\[(?:The user sent|User sent)[^\]']*(?:'(?P<name>[^']+)')?[^\]]*?saved at: "
                     r"(?P<path>\S+?)(?:\.(?=\s)|\](?=\s|$)|$)[^\]]*\]?", re.I)
_MARK = re.compile(r"^\s*(?:\(?\d{1,2}\s*[).:\-]|[-•*▪◦·]|\[\s?\]|step\s*\d+\s*[:.)-]?)\s+", re.I)
_INLINE = re.compile(r"(?:(?<=\s)|^)\(?(\d{1,2})[).]\s+")
_DUE = re.compile(r"\b(?:by|due|before|on)?\s*(today|tomorrow|tmrw|tmr|monday|tuesday|wednesday|thursday|friday|"
                  r"saturday|sunday|in \d+ days?|\d{4}-\d{2}-\d{2})\b", re.I)
_OWNER = re.compile(r"(?:<@(U[A-Z0-9]+)(?:\|[^>]*)?>|\b(?:for|to|assign(?:ed)?\s+to|owner:?|by)\s+@?([A-Za-z][\w.]{1,30})"
                    r"|(?<!\w)@([A-Za-z][\w.]{1,30}))", re.I)
_FILEWORDS = re.compile(r"\b(pdf|file|files|docx|deck|ppt|pptx|xlsx|csv|attached|attachment|image|png|jpe?g|"
                        r"video|mp4|this format|screenshot)\b", re.I)


def attachments_in(text):
    """[(display name, saved path)] for every file Hermes noted in the message."""
    return [(m.group("name") or m.group("path").rsplit("/", 1)[-1], m.group("path")) for m in _ATTACH.finditer(text or "")]


def split_items(text):
    """(preamble, [item texts]) from a numbered / bulleted message ('1) …', '2. …', '- …', '•'),
    continuation lines ('link: https://…') stay with their item; '1) a 2) b' on one line works too."""
    body = _ATTACH.sub(" ", text or "")
    pre, items = [], []
    for ln in body.splitlines():
        if _MARK.match(ln):
            items.append(_MARK.sub("", ln, count=1).strip())
        elif ln.strip():
            if items:
                items[-1] += "\n" + ln.strip()
            else:
                pre.append(ln.strip())
    if len(items) < 2:                     # "1) build this 2) build that" on one line
        flat = " ".join(body.split())
        parts = _INLINE.split(flat)
        if len(parts) >= 5:                # [pre, '1', a, '2', b, ...]
            nums = parts[1::2]
            if nums[:2] == ["1", "2"]:
                return parts[0].strip(), [p.strip() for p in parts[2::2] if p.strip()]
    return " ".join(pre), [i for i in items if i]


def _owner_in(text, people):
    lead = re.match(r"\s*@?([A-Za-z][\w.]{1,30})\s*[:\-–]\s", text or "")      # "Shravya: write …"
    if lead:
        oid, _, problem = resolve_owner(lead.group(1), people)
        if oid and not problem:
            return oid
    for m in _OWNER.finditer(text or ""):
        cand = m.group(1) or m.group(2) or m.group(3)
        if not cand or cand.lower() in ("me", "the", "this", "that", "it", "today", "tomorrow", "us", "him", "her",
                                         "them", "review", "client", "all"):
            continue
        oid, name, problem = resolve_owner(cand, people)
        if oid and not problem:
            return oid
    return None


def _clean_title(text):
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", text or "")          # Slack <url|label> → label
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"\b(links?|url|doc|docs|ref|reference)\s*[:\-]\s*(?=$|\s)", "", t, flags=re.I)
    t = " ".join(t.split()).strip(" -:,.;")
    return (t[:1].upper() + t[1:])[:200] if t else ""


def parse_message(text, default_owner=None, people=None, files=None):
    """A message → task items, each with its own owner, due date, links and files.
    Owner: named in the item, else named in the intro ('for Naga: …'), else default_owner.
    Files: the attachments in the message (plus `files`) go to the item that mentions them (by name, or
    'pdf / file / attached …'); if no item does, a single item gets them, otherwise every item."""
    from . import sharing
    pre, raw = split_items(text)
    if not raw:
        raw = [_ATTACH.sub(" ", text or "").strip()]
    everyone_owner = _owner_in(pre, people) or default_owner
    attached = attachments_in(text) + [(str(f).rsplit("/", 1)[-1], str(f)) for f in (files or [])]
    items = []
    for it in raw:
        due = _DUE.search(it)
        lead = re.match(r"\s*@?([A-Za-z][\w.]{1,30})\s*[:\-–]\s+", it)
        shown = it[lead.end():] if lead and _owner_in(it[:lead.end()], people) else it   # "Shravya: write X" → "Write X"
        shown = _DUE.sub(" ", shown) if due else shown                                   # the date lives in `due`
        items.append({"title": _clean_title(shown) or it[:200], "owner": _owner_in(it, people) or everyone_owner,
                      "due": due.group(1).lower().replace("tmrw", "tomorrow").replace("tmr", "tomorrow") if due else None,
                      "links": sharing.links_in(it), "files": [], "notes": it if len(it) > 200 or "http" in it else None})
    for name, path in attached:
        stem = re.sub(r"\.[a-z0-9]{2,5}$", "", name.lower())
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        hits = [i for i, it in enumerate(raw) if stem and stem in it.lower()] or \
               [i for i, it in enumerate(raw) if ext and re.search(rf"\b{re.escape(ext)}\b", it, re.I)] or \
               [i for i, it in enumerate(raw) if _FILEWORDS.search(it)]
        for i in (hits if hits else range(len(items))):
            items[i]["files"].append(path)
    return items


_AI_SCHEMA = {
    "type": "object",
    "properties": {"tasks": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "owner": {"type": "string"},
            "due": {"type": "string"},
            "links": {"type": "array", "items": {"type": "string"}},
            "files": {"type": "array", "items": {"type": "string"}},
            "notes": {"type": "string"},
        },
        "required": ["title", "owner", "due", "links", "files", "notes"],
        "additionalProperties": False}}},
    "required": ["tasks"],
    "additionalProperties": False,
}


def ai_split(text, default_owner=None, people=None, files=None, client=None):
    """Any format → task items, by a small model (structured JSON), then checked against the message:
    links must appear in it, files must be ones that were attached, owners must be real teammates.
    None when the model isn't available (caller falls back to parse_message)."""
    import json as _json
    from datetime import date as _date
    from . import sharing, slackui
    from .settings import env
    if client is None:
        from . import ai
        client = ai.client(timeout=45, max_retries=1)
        if client is None:
            return None
    everyone = people if people is not None else slackui.people()
    attached = attachments_in(text) + [(str(f).rsplit("/", 1)[-1], str(f)) for f in (files or [])]
    body = _ATTACH.sub(" ", text or "").strip()
    sender = next((p["real_name"] or p["name"] for p in everyone if p["id"] == default_owner), None)
    today = _date.today()
    team = ", ".join(sorted({p["real_name"] or p["name"] for p in everyone if p.get("real_name") or p.get("name")}))
    prompt = (
        f"Today is {today:%A %Y-%m-%d}. The message below was sent by {sender or 'a teammate'} to the agency's "
        f"task bot. Teammates: {team}.\n"
        f"Attached files: {', '.join(n for n, _ in attached) or 'none'}.\n\n"
        "Turn it into tasks, whatever its format (numbered, bullets, prose, mixed, typos):\n"
        "- One task per distinct thing someone has to do. Don't split one job into steps, don't merge separate jobs.\n"
        "- title: short imperative, without URLs, owner names or dates.\n"
        "- owner: the teammate's full name exactly as in the list if the message gives it to someone; 'nobody' if "
        "it says the task is open for anyone / no assignee; else ''.\n"
        "- due: YYYY-MM-DD if a date/day is given for it ('tomorrow', 'by friday', 'EOD'), else ''.\n"
        "- links: every URL that belongs to THIS task, copied exactly. A URL that clearly applies to every task "
        "goes on every task.\n"
        "- files: names of the attached files that belong to THIS task ('this pdf', 'the deck', or the name). If "
        "it's unclear and there is one task, put them on it; if several, put them on the tasks they best fit.\n"
        "- notes: any useful detail from the message for this task (context, client, specs), else ''.\n\n"
        f"Message:\n<<<\n{body[:6000]}\n>>>")
    try:
        resp = client.messages.create(
            model=env("PX_ROUTINE_MODEL") or "claude-haiku-5-5", max_tokens=4000,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": _AI_SCHEMA}})
        if getattr(resp, "stop_reason", None) == "refusal":
            return None
        raw = next(b.text for b in resp.content if getattr(b, "type", "") == "text")
        out = _json.loads(raw).get("tasks") or []
    except Exception:  # noqa: BLE001 — model down / quota / bad JSON: regex parser takes over
        return None
    real_links = sharing.links_in(text)
    by_name = {n.lower(): p for n, p in attached}
    items = []
    for t in out:
        title = " ".join((t.get("title") or "").split())[:200]
        if not title:
            continue
        oid = None
        if is_nobody(t.get("owner")):
            oid = "nobody"
        elif (t.get("owner") or "").strip():
            oid, _, problem = resolve_owner(t["owner"], everyone)
            oid = None if problem else oid
        links = [u for u in real_links if any(u.startswith(x.rstrip("/.")) or x.startswith(u) for x in t.get("links") or [])]
        fl = []
        for f in t.get("files") or []:
            hit = by_name.get(f.lower()) or next((p for n, p in attached if f.lower() in n.lower() or n.lower() in f.lower()), None)
            if hit and hit not in fl:
                fl.append(hit)
        items.append({"title": title, "owner": oid or default_owner, "due": (t.get("due") or None),
                      "links": links, "files": fl, "notes": (t.get("notes") or None)})
    if not items:
        return None
    assigned = {p for it in items for p in it["files"]}
    for _, path in attached:                     # nothing gets lost: an unplaced file goes to every task
        if path not in assigned:
            for it in items:
                it["files"].append(path)
    placed = {u for it in items for u in it["links"]}
    for u in real_links:                         # same for a link the model dropped
        if u not in placed:
            for it in items:
                it["links"].append(u)
    return items


def split_tasks(text, default_owner=None, people=None, files=None):
    """AI first (any format), the rule-based parser when the model isn't reachable."""
    return ai_split(text, default_owner, people, files) or parse_message(text, default_owner, people, files)


# ---------------------------------------------------------------- writes

def add(conn, items, created_by=None, people=None, notify_owners=True, source="manual", source_ref=None,
        share=None):
    """Add tasks: items = [{title, owner, due, client, notes, links, files, access}]. Each owner is DMed once
    with their new tasks, and gets the links (Google files shared with them in Drive) and files with them."""
    from . import sharing
    share = share or sharing.share_task
    added, problems, per_owner, shared = [], [], {}, {}
    for it in items:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        oid, oname, problem = resolve_owner(it.get("owner"), people) \
            if it.get("owner") and not is_nobody(it.get("owner")) else (None, None, None)
        if problem:
            problems.append({"title": title, "owner": it.get("owner"), "problem": problem})
        try:
            due = parse_due(it.get("due"))
        except ValueError:
            due, _ = None, problems.append({"title": title, "problem": f"couldn't read due date {it.get('due')!r}"})
        given = it.get("links") or []
        links = sharing.links_in(" ".join(given) if isinstance(given, list) else str(given), title, it.get("notes"))
        files = [str(f) for f in (it.get("files") or []) if str(f).strip()]
        row = conn.execute(
            """INSERT INTO team_tasks(title, owner_slack, owner_name, client, due, source, source_ref, notes, created_by,
                                      links, files)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::text[],%s::jsonb) RETURNING *""",
            (title[:500], oid, oname, (it.get("client") or None) and it["client"].lstrip("@").lower(), due,
             it.get("source") or source, it.get("source_ref") or source_ref, it.get("notes"), created_by,
             links, json.dumps(files))).fetchone()
        added.append(row)
        if oid and oid != created_by:
            per_owner.setdefault(oid, []).append(row)
            if links or files:
                try:
                    shared[row["id"]] = share(conn, row, oid, created_by, it.get("access") or "edit", people)
                except Exception as e:  # noqa: BLE001 — the task exists; say what couldn't be shared
                    problems.append({"title": title, "problem": f"couldn't share its links/files: {e}"})
    conn.commit()
    to_list(conn, added)
    if notify_owners:
        for oid, rows in per_owner.items():
            notify.dm([oid], "📝 New task" + ("s" if len(rows) > 1 else "") + " for you:\n"
                      + "\n".join(_dm_block(r, shared.get(r["id"])) for r in rows)
                      + "\nReply `done TASK-n` here when finished, or tell me if a date is wrong.")
    return [dict(view(r), **({"shared": shared[r["id"]]} if r["id"] in shared else {})) for r in added], problems


def _dm_block(r, result=None):
    """A task in its owner's DM: the line, who gave it, the notes, and every link / file that comes with it."""
    from . import sharing
    out = [line(r)]
    if r.get("created_by"):
        out.append(f"   _from {_assigner(r)}_")
    if r.get("notes"):
        out.append("   " + " ".join(str(r["notes"]).split())[:600])
    if result:
        out += sharing.dm_lines(result)
    else:
        for u in r.get("links") or []:
            out.append(f"   🔗 <{u}|{sharing.label(u)}>")
    return "\n".join(out)


def update(conn, task_code, by=None, status=None, due=None, owner=None, title=None, note=None, people=None,
           links=None, files=None, access="edit"):
    tid = parse_code(task_code)
    row = conn.execute("SELECT * FROM team_tasks WHERE id = %s", (tid,)).fetchone()
    if not row:
        raise ValueError(f"no task {code(tid)}")
    sets, vals, unassign = [], [], False
    if status:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        sets.append("status = %s")
        vals.append(status)
        sets.append("done_at = " + ("now()" if status == "done" else "NULL"))
    if due is not None:
        sets.append("due = %s")
        vals.append(parse_due(due) if due else None)
    if owner and is_nobody(owner):                       # "remove the assignee" → open for anyone
        sets += ["owner_slack = NULL", "owner_name = NULL"]
        owner = None
        unassign = True
    elif owner:
        oid, oname, problem = resolve_owner(owner, people)
        if problem:
            raise ValueError(problem)
        sets += ["owner_slack = %s", "owner_name = %s"]
        vals += [oid, oname]
    if title:
        sets.append("title = %s")
        vals.append(title[:500])
    if note:
        sets.append("notes = coalesce(notes || E'\\n', '') || %s")
        vals.append(f"{date.today().isoformat()} {note}")
    from . import sharing
    new_links = [u for u in sharing.links_in(" ".join(links) if isinstance(links, list) else (links or ""), note or "")
                 if u not in (row.get("links") or [])]
    new_files = [str(f) for f in (files or []) if str(f).strip() and str(f) not in (row.get("files") or [])]
    if new_links:
        sets.append("links = coalesce(links, '{}') || %s::text[]")
        vals.append(new_links)
    if new_files:
        sets.append("files = coalesce(files, '[]'::jsonb) || %s::jsonb")
        vals.append(json.dumps(new_files))
    if not sets:
        return view(row)
    sets.append("updated_at = now()")
    row = conn.execute(f"UPDATE team_tasks SET {', '.join(sets)} WHERE id = %s RETURNING *", (*vals, tid)).fetchone()
    conn.commit()
    if status in ("done", "open"):
        try:
            from . import lists
            lists.set_done(conn, row, status == "done")
        except Exception:  # noqa: BLE001 — the List is a mirror; the task itself is updated
            pass
    if new_links or new_files or title or due is not None or owner or unassign:
        try:
            from . import lists
            lists.update_item(conn, row)
        except Exception:  # noqa: BLE001
            pass
    shared = None
    if (new_links or new_files) and row["owner_slack"] and not owner:
        try:
            shared = sharing.share_task(conn, {**row, "links": new_links, "files": new_files}, row["owner_slack"],
                                        by, access, people)
        except Exception as e:  # noqa: BLE001
            shared = {"error": str(e)[:200]}
        if row["owner_slack"] != by:
            lines = sharing.dm_lines(shared) if shared and "error" not in shared else \
                [f"   🔗 <{u}|{sharing.label(u)}>" for u in new_links]
            notify.dm([row["owner_slack"]], f"📎 New material for *{code(row)}* {row['title']}:\n" + "\n".join(lines))
    if status == "blocked":
        notify.dm([o for o in notify.owners() if o != by],
                  f"🚧 {row['owner_name'] or 'Someone'} is blocked on {code(row)} {row['title']}"
                  + (f": {note}" if note else "") + ". Can you help unblock it?")
    if owner and row["owner_slack"] and row["owner_slack"] != by:
        result = None
        if row.get("links") or row.get("files"):
            try:
                from . import sharing
                result = sharing.share_task(conn, row, row["owner_slack"], by, "edit", people)
            except Exception:  # noqa: BLE001 — the reassignment stands; the DM still carries the links
                result = None
        notify.dm([row["owner_slack"]], f"📝 {code(row)} is now yours:\n" + _dm_block(row, result))
    out = view(row)
    if shared:
        out["shared"] = shared
    return out


def to_list(conn, rows, day=None):
    """Mirror new tasks into today's Slack List (best effort: never blocks adding a task)."""
    from .settings import env
    if (env("PX_DAILY_LIST") or "on").lower() in ("off", "0", "false") or not rows:
        return
    try:
        from . import lists, standup
        team = [p["id"] for p in standup.members(standup.config(conn))]
        for r in rows:
            if r["status"] in OPEN:
                lists.add_task(conn, r, day=day or _local_today(conn), member_ids=team)
    except Exception:  # noqa: BLE001
        pass


def _local_today(conn):
    from zoneinfo import ZoneInfo
    from . import standup
    return datetime.now(ZoneInfo(standup.config(conn)["timezone"])).date()


# ---------------------------------------------------------------- reads

def view(r):
    return {"code": code(r), "title": r["title"], "owner": r["owner_name"], "owner_id": r["owner_slack"],
            "client": r["client"], "due": r["due"].isoformat() if r["due"] else None, "status": r["status"],
            "source": r["source"], "assigned_by": _assigner(r), "notes": r["notes"], "links": list(r.get("links") or []),
            "files": len(r.get("files") or [])}


def _assigner(r):
    """Who gave this task: a person's name, or where it came from (meeting / standup / List)."""
    if r.get("created_by"):
        try:
            from . import slackui
            return slackui.person_name(r["created_by"]) or r["created_by"]
        except Exception:  # noqa: BLE001
            return r["created_by"]
    return {"meeting": "a meeting (Read AI)", "standup": "standup", "list": "the Slack List"}.get(r.get("source"),
                                                                                                r.get("source") or "unknown")


def line(r, today=None):
    today = today or date.today()
    due = ""
    if r["due"]:
        late = (today - r["due"]).days
        due = f" · due {r['due']:%a %d %b}" + (f" (*{late}d overdue*)" if late > 0 else " (today)" if late == 0 else "")
    client = f" · @{r['client']}" if r.get("client") else ""
    status = "" if r["status"] == "open" else f" · _{r['status']}_"
    extras = len(r.get("links") or []) + len(r.get("files") or [])
    clip = f" · 🔗{extras}" if extras else ""
    open_to_all = "" if r.get("owner_slack") else " · _open, anyone can take it_"
    return f"• *{code(r)}* {r['title']}{client}{due}{status}{open_to_all}{clip}"


def listing(conn, owner_id=None, status="open", client=None, overdue=False, limit=50):
    q, vals = ["1=1"], []
    if owner_id:
        q.append("owner_slack = %s")
        vals.append(owner_id)
    if status == "open":
        q.append("status IN ('open','doing','blocked')")
    elif status and status != "all":
        q.append("status = %s")
        vals.append(status)
    if client:
        q.append("client = %s")
        vals.append(client.lstrip("@").lower())
    if overdue:
        q.append("due < current_date")
    rows = conn.execute(f"SELECT * FROM team_tasks WHERE {' AND '.join(q)} "
                        "ORDER BY due NULLS LAST, id LIMIT %s", (*vals, limit)).fetchall()
    return rows


def reminders(conn, today=None):
    """{owner_id: [rows]} of open tasks due today or overdue, not yet reminded today; marks them."""
    today = today or date.today()
    rows = conn.execute("""SELECT * FROM team_tasks WHERE status IN ('open','doing','blocked')
                           AND owner_slack IS NOT NULL AND due <= %s
                           AND (reminded_on IS NULL OR reminded_on < %s) ORDER BY due, id""",
                        (today, today)).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["owner_slack"], []).append(r)
    if rows:
        conn.execute("UPDATE team_tasks SET reminded_on = %s WHERE id = ANY(%s)", (today, [r["id"] for r in rows]))
        conn.commit()
    return out


def send_reminders(conn, today=None):
    sent = 0
    for oid, rows in reminders(conn, today).items():
        sent += notify.dm([oid], "☀️ Due today or overdue:\n" + "\n".join(line(r, today) for r in rows)
                          + "\nReply `done TASK-n`, or tell me a new date.")
    return sent


# ---------------------------------------------------------------- tools

def _ok(**d):
    return json.dumps({"success": True, **d}, ensure_ascii=False, default=str)


def _err(e):
    return json.dumps({"success": False, "error": str(e)})


def _asker():
    from . import connections
    return connections.current_user()


def task_add(params, **_):
    conn = ledger.connect()
    try:
        if params.get("text") and not params.get("items"):
            # The person's whole message: split it here, so every item keeps its own links and files.
            items = split_tasks(params["text"], params.get("owner") or _asker(), files=params.get("files"))
            for it in items:
                if params.get("due") and not it.get("due"):
                    it["due"] = params["due"]
                if params.get("client"):
                    it["client"] = params["client"]
                if params.get("access"):
                    it["access"] = params["access"]
        else:
            items = params.get("items") or [params]
        if params.get("items"):           # links / files / access given once apply to every item that has none
            items = [dict(it, **{k: params[k] for k in ("links", "files", "access") if params.get(k) and not it.get(k)})
                     for it in items]
        added, problems = add(conn, items, created_by=_asker(), source=params.get("source") or "manual",
                              source_ref=params.get("source_ref"))
        return _ok(added=added, problems=problems)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def task_list(params, **_):
    conn = ledger.connect()
    try:
        who = (params.get("owner") or "me").strip()
        oid = None
        if who.lower() == "me":
            oid = _asker()
        elif who.lower() not in ("all", "everyone", "team"):
            oid, _, problem = resolve_owner(who)
            if problem:
                return _err(problem)
        rows = listing(conn, oid, params.get("status") or "open", params.get("client"), bool(params.get("overdue")),
                       min(params.get("limit") or 50, 200))
        return _ok(count=len(rows), tasks=[view(r) for r in rows], text="\n".join(line(r) for r in rows) or "No tasks.")
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


def task_update(params, **_):
    conn = ledger.connect()
    try:
        return _ok(task=update(conn, params["code"], by=_asker(), status=params.get("status"), due=params.get("due"),
                               owner=params.get("owner"), title=params.get("title"), note=params.get("note"),
                               links=params.get("links"), files=params.get("files"),
                               access=params.get("access") or "edit"))
    except Exception as e:  # noqa: BLE001
        return _err(e)
    finally:
        conn.close()


_S = {"type": "string"}
_LIST = {"type": "array", "items": _S}
_ACCESS = {"type": "string", "enum": ["edit", "comment", "view"]}
_ITEM = {"type": "object", "properties": {"title": _S, "owner": _S, "due": _S, "client": _S, "notes": _S,
                                          "links": _LIST, "files": _LIST, "access": _ACCESS},
         "required": ["title"]}

TOOLS = [
    ("task_add", task_add,
     "Add team tasks (one, or several with items). owner = a teammate's name, @handle, Slack id or email, or "
     "'nobody' for an open task with no assignee that anyone can pick up (no DM is sent); "
     "due = YYYY-MM-DD, 'today', 'tomorrow', 'friday', 'in 3 days'. Owners get a DM. Use for 'add a task for …', "
     "meeting action items (source 'meeting', source_ref = meeting id) and standup answers (source 'standup'). "
     "ALWAYS pass every doc, link and file the person mentions or attaches: links = URLs (Google Docs/Sheets/Slides/"
     "Drive are shared with the owner in Drive, edit access by default; Canva/Figma/Notion/other links go in their "
     "DM), files = Slack file ids/links or the saved path of a file they sent you (uploaded into the owner's DM). "
     "access: edit (default) | comment | view. EASIEST for a list of things ('1) build X link: … 2) do Y' with "
     "links and attached files): pass text = their whole message as-is (owner = default owner if they named one "
     "for all, else it's them) and I split it into tasks (AI reads any format; each task keeps its own links and files). "
     "Then tell the person exactly what was shared (each added task's "
     "'shared' notes), including any link they must open up themselves (e.g. Canva sharing settings).",
     {"title": _S, "owner": _S, "due": _S, "client": _S, "notes": _S, "links": _LIST, "files": _LIST,
      "access": _ACCESS, "items": {"type": "array", "items": _ITEM}, "source": _S, "source_ref": _S,
      "text": {"type": "string", "description": "The person's whole message (list of tasks with links/files): "
                                                "split into tasks automatically."}}, []),
    ("task_list", task_list,
     "List team tasks. owner: 'me' (default), a name, or 'all'. status: open (default: open/doing/blocked), "
     "done, all… Optional client, overdue=true.",
     {"owner": _S, "status": _S, "client": _S, "overdue": {"type": "boolean"}, "limit": {"type": "integer"}}, []),
    ("task_update", task_update,
     "Update a task by code (TASK-12): status open|doing|blocked|done|dropped, new due date, new owner (DMed), "
     "title, or a note. Use for 'done TASK-12', 'move TASK-3 to Friday', 'give TASK-5 to Shravya'. "
     "owner='nobody' removes the assignee (task stays open for anyone; also cleared on the Slack List): use it "
     "for 'remove me as assignee', 'no assignee', 'open for all'. Tasks do NOT need an owner. "
     "links / files add material to an existing task ('add this doc/canvas to TASK-40'): the owner gets access "
     "(Google files shared in Drive, Slack canvases shared, files uploaded to their DM) and a DM, and the "
     "task's List row is updated. Several tasks: call task_update once per task, in parallel.",
     {"code": _S, "status": {"type": "string", "enum": list(STATUSES)}, "due": _S, "owner": _S, "title": _S,
      "note": _S, "links": _LIST, "files": _LIST, "access": _ACCESS}, ["code"]),
]


def register(ctx, toolset="tasks"):
    for name, fn, description, props, required in TOOLS:
        ctx.register_tool(name=name, toolset=toolset, handler=fn,
                          schema={"name": name, "description": description,
                                  "parameters": {"type": "object", "properties": props, "required": required}})
