#!/usr/bin/env python3
"""Week action-point dashboard, backed by Home.md.

Home.md is the source of truth. The page reads the checkbox lines anchored with
Obsidian block ids (^task-key) and writes changes straight back to them, so
ticking in the browser and ticking in Obsidian are the same act.

    python3 homedash.py          # serve on http://127.0.0.1:8765

Task wording, due dates, priorities and Jira links come from tasks.json and are
never written back - edit those in tasks.json, edit state in Home.md or the page.
"""

import json
import os
import re
import sys
import tempfile
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent

# Defaults suit a vault laid out as <vault>/99 Meta/task-dashboard/. Override any
# of them with environment variables to use a different layout.
VAULT = Path(os.environ.get("BOARD_VAULT", HERE.parent.parent)).resolve()
HOME_MD = Path(os.environ.get("BOARD_NOTE", VAULT / "Home.md")).resolve()
PAGE = Path(os.environ.get("BOARD_PAGE", VAULT / "Week Action Points.html")).resolve()
TASKS_JSON = Path(os.environ.get("BOARD_TASKS", HERE / "tasks.json")).resolve()
PORT = int(os.environ.get("BOARD_PORT", "8765"))

SECTION_START = os.environ.get("BOARD_SECTION_START", "## This week")
SECTION_END = os.environ.get("BOARD_SECTION_END", "## Open tasks across the vault")

# Obsidian keeps whatever character sits between the brackets, so the five
# states round-trip cleanly. Anything unrecognised is treated as "todo".
# "not_my_task" is set by hand from the page (or in Obsidian with `- [-]`) when
# an item lands on the board but isn't actually the user's to do — the scheduled
# refresh must never set or clear it itself, only the person does.
MARK_TO_STATUS = {" ": "todo", "/": "doing", "!": "blocked", "x": "done", "X": "done",
                  "-": "not_my_task"}
STATUS_TO_MARK = {"todo": " ", "doing": "/", "blocked": "!", "done": "x",
                   "not_my_task": "-"}

# A task blocked longer than this needs a nudge — see _record_blocked_transition
# and build_payload's "days_blocked".
BLOCKED_WARN_DAYS = 3

# A task that has been done for longer than this moves from Done to the Archive
# lane — see _record_done_transition and build_payload's "archived". Archive is
# derived from the date, not a checkbox state, so Home.md still just says [x].
ARCHIVE_AFTER_DAYS = 7
# done_since for tasks ticked before the date was tracked: the real day is
# unknown, so they count as already archived.
DONE_DATE_UNKNOWN = "unknown"

TASK_RE = re.compile(r"^(?P<indent>\s*)- \[(?P<mark>.)\] (?P<text>.*?)\s*\^(?P<key>[\w-]+)\s*$")
NOTE_RE = re.compile(r"^\s+- note:\s?(?P<note>.*)$")

# ---- Waiting on customer ----
#
# A task tagged WAITING_TAG has the ball with the customer. The board keeps it
# in a hidden lane until it has waited more than WAITING_WARN_DAYS, then puts it
# back in To do as a chase. The clock runs from `waiting_since` in tasks.json:
# the date of the last Jira activity on the linked ticket (set by the scheduled
# refresh), or the day the tag was added when there is no ticket.
WAITING_TAG = "Waiting on customer"
WAITING_WARN_DAYS = 3

# ---- Subtasks ----
#
# A subtask is an ordinary task with `parent` set to another task's key. In
# Home.md it is an indented checkbox line inside the parent's block, with its
# own ^key, so status and notes work exactly as for a card. The board shows it
# inside the parent card instead of as a card of its own.


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def block_end(lines, i, end=None):
    """Index just past task line i's block: its notes and any subtask lines
    (anything more indented than it, up to the first blank line)."""
    end = len(lines) if end is None else end
    j = i + 1
    base = _indent(lines[i])
    while j < end and lines[j].strip() and _indent(lines[j]) > base:
        j += 1
    return j


class HomeMdError(RuntimeError):
    pass


def read_tasks():
    return json.loads(TASKS_JSON.read_text())


def write_tasks(data):
    """Replace tasks.json atomically, same trick as write_home."""
    body = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(TASKS_JSON.parent), prefix=".tasks.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, TASKS_JSON)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


_UNSET = object()


def set_task_fields(key, workstream=None, tags=None, detail=None, due=_UNSET, refs=None,
                    title=None):
    """Update the wording-side fields (title, workstream, tags, detail, due, refs) for one task.

    The board shows the title from tasks.json; the text on the Home.md line is
    the person's own wording and is left alone.

    `due` uses a sentinel rather than None so a caller can clear a due date by
    passing None explicitly.

    These live in tasks.json, not Home.md — they aren't a checkbox state, they're
    part of how the task is described. Editable from the web UI so a miscategorised
    workstream or a tag doesn't require hand-editing JSON.
    """
    data = read_tasks()
    task = next((t for t in data["tasks"] if t["key"] == key), None)
    if task is None:
        return None
    if tags is not None:
        had = WAITING_TAG in (task.get("tags") or [])
        has = WAITING_TAG in tags
        if has and not had and not task.get("waiting_since"):
            task["waiting_since"] = date.today().isoformat()
        elif had and not has:
            task["waiting_since"] = None
    if title is not None:
        task["title"] = title
    if workstream is not None:
        task["workstream"] = workstream
    if tags is not None:
        task["tags"] = tags
    if detail is not None:
        task["detail"] = detail
    if due is not _UNSET:
        task["due"] = due
    if refs is not None:
        task["refs"] = refs
    write_tasks(data)
    return task


# ---- Important notices and who's away ----
#
# Both live in tasks.json beside the tasks, and neither is tied to a week: the
# week roll leaves notices alone and only tidies away-entries that have ended.
#
# A notice is a standing rule ("tell customers when cloud restarts scoring").
# It stays at the top of the board until someone takes it off, and taking it
# off needs a `recorded_in` — where the rule now lives (Important Notices.md, a
# wiki page, the team runbook) — so nothing drops off the board without
# being written down somewhere first. Retired notices are kept, not deleted.
#
# An away-entry is one person out for a date range, inclusive at both ends.
# It shows from the day it is added until the day after `to`.


class BoardError(ValueError):
    pass


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48] or "item"


def _iso(value, field):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise BoardError(f"{field} must be YYYY-MM-DD, got {value!r}")


def active_notices(data):
    return [n for n in data.get("notices", []) if not n.get("retired_on")]


def add_notice(title, text, issued_by="", since=None, source="", notice_id=None):
    """Add a notice. Idempotent on id (a slug of the title by default)."""
    title, text = (title or "").strip(), (text or "").strip()
    if not title:
        raise BoardError("a notice needs a title")
    data = read_tasks()
    notices = data.setdefault("notices", [])
    nid = notice_id or _slug(title)
    existing = next((n for n in notices if n["id"] == nid), None)
    if existing:
        return existing, False
    notice = {
        "id": nid,
        "title": title,
        "text": text,
        "issued_by": (issued_by or "").strip(),
        "since": _iso(since, "since") if since else date.today().isoformat(),
        "source": (source or "").strip(),
        "added_on": date.today().isoformat(),
        "recorded_in": None,
        "retired_on": None,
    }
    notices.append(notice)
    write_tasks(data)
    return notice, True


def retire_notice(nid, recorded_in):
    """Take a notice off the board. Refuses unless it says where it is recorded."""
    recorded_in = (recorded_in or "").strip()
    if not recorded_in:
        raise BoardError("say where the notice is recorded before taking it off")
    data = read_tasks()
    notice = next((n for n in data.get("notices", []) if n["id"] == nid), None)
    if notice is None:
        raise BoardError(f"no such notice: {nid}")
    if notice.get("retired_on"):
        return notice, False
    notice["recorded_in"] = recorded_in
    notice["retired_on"] = date.today().isoformat()
    write_tasks(data)
    return notice, True


def current_away(data, today=None):
    """Away-entries that haven't ended yet, soonest first."""
    today = (today or date.today()).isoformat()
    rows = [a for a in data.get("away", []) if a["to"] >= today]
    return sorted(rows, key=lambda a: (a["from"], a["who"].lower()))


def add_away(who, start, end, note="", source=""):
    """Record someone as away. Idempotent on (who, from, to)."""
    who = (who or "").strip()
    if not who:
        raise BoardError("who is away?")
    start, end = _iso(start, "from"), _iso(end, "to")
    if end < start:
        raise BoardError(f"'to' ({end}) is before 'from' ({start})")
    data = read_tasks()
    away = data.setdefault("away", [])
    aid = f"{_slug(who)}-{start}-{end}"
    existing = next((a for a in away if a["id"] == aid), None)
    if existing:
        return existing, False
    entry = {"id": aid, "who": who, "from": start, "to": end,
             "note": (note or "").strip(), "source": (source or "").strip()}
    away.append(entry)
    write_tasks(data)
    return entry, True


def remove_away(aid):
    """Delete an away-entry — for one added by mistake, or a leave that was cancelled."""
    data = read_tasks()
    away = data.get("away", [])
    entry = next((a for a in away if a["id"] == aid), None)
    if entry is None:
        raise BoardError(f"no such away entry: {aid}")
    away.remove(entry)
    write_tasks(data)
    return entry


# ---- Workstreams ----
#
# The list in tasks.json is what the board's area chips, the card picker and
# `sync.py add --workstream` accept. Colours used to follow list order, so
# removing one area would repaint every area after it; the first add or remove
# pins the current colours in `workstream_colors` so each area keeps its own.

PALETTE = ["#c2703a", "#9a5b8c", "#3f7a9a", "#b4462c",
           "#4a7c59", "#7a6aa8", "#6d6a63", "#8c6d3f",
           "#2f8a8a", "#a8576b", "#5c7f2e", "#3d5f9e"]
OPEN_STATUSES = ("todo", "doing", "blocked")


def _pin_colors(data):
    names = data.setdefault("workstreams", [])
    colors = data.setdefault("workstream_colors", {})
    for i, name in enumerate(names):
        colors.setdefault(name, PALETTE[i % len(PALETTE)])
    return colors


def add_workstream(name):
    """Add an area to the list. Idempotent on the name."""
    name = " ".join((name or "").split())
    if not name:
        raise BoardError("workstream name is empty")
    if len(name) > 40:
        raise BoardError("keep the workstream name under 40 characters")
    data = read_tasks()
    names = data.setdefault("workstreams", [])
    if name in names:
        return name, False
    colors = _pin_colors(data)
    used = set(colors.values())
    colors[name] = next((c for c in PALETTE if c not in used), PALETTE[len(names) % len(PALETTE)])
    names.append(name)
    write_tasks(data)
    return name, True


def remove_workstream(name):
    """Take an area off the list. Refused while any open task (to do, doing,
    blocked) still uses it: move those first. Done and not-my-task cards keep
    the old name as a record of where they sat."""
    data = read_tasks()
    names = data.get("workstreams") or []
    if name not in names:
        raise BoardError(f"no such workstream: {name}")
    _, found = read_home()
    still_open = [t["title"] for t in data["tasks"]
                  if t["workstream"] == name
                  and (found[t["key"]]["status"] if t["key"] in found else t.get("status", "todo"))
                  in OPEN_STATUSES]
    if still_open:
        raise BoardError(f"{len(still_open)} open task(s) still in {name}; move them first: "
                         + "; ".join(still_open[:3]))
    _pin_colors(data)
    names.remove(name)
    data["workstream_colors"].pop(name, None)
    write_tasks(data)
    return name


def rename_workstream(old, new):
    """Rename an area, or fold it into another one that already exists.

    Every task filed under `old` (open or done) moves to `new`. A plain rename
    keeps the area's colour and place in the list; folding into an existing area
    keeps that area's colour and drops `old` from the list.
    """
    new = " ".join((new or "").split())
    if not new:
        raise BoardError("new workstream name is empty")
    if len(new) > 40:
        raise BoardError("keep the workstream name under 40 characters")
    data = read_tasks()
    names = data.setdefault("workstreams", [])
    if old not in names:
        raise BoardError(f"no such workstream: {old}")
    if old == new:
        return 0, False
    colors = _pin_colors(data)
    merged = new in names
    if merged:
        names.remove(old)
        colors.pop(old, None)
    else:
        names[names.index(old)] = new
        colors[new] = colors.pop(old)
    moved = 0
    for t in data["tasks"]:
        if t.get("workstream") == old:
            t["workstream"] = new
            moved += 1
    write_tasks(data)
    return moved, merged


def read_home():
    """Return (lines, {key: {...}}) parsed from the week section of Home.md."""
    if not HOME_MD.exists():
        raise HomeMdError(f"{HOME_MD} not found")
    lines = HOME_MD.read_text().split("\n")

    try:
        start = next(i for i, l in enumerate(lines) if l.startswith(SECTION_START))
        end = next(i for i, l in enumerate(lines) if l.startswith(SECTION_END))
    except StopIteration:
        raise HomeMdError(
            f"Could not find the '{SECTION_START}' ... '{SECTION_END}' section in Home.md"
        )

    found = {}
    for i in range(start, end):
        m = TASK_RE.match(lines[i])
        if not m:
            continue
        note_lines = []
        j = i + 1
        while j < end and NOTE_RE.match(lines[j]):
            note_lines.append(NOTE_RE.match(lines[j]).group("note"))
            j += 1
        found[m.group("key")] = {
            "line": i,
            "status": MARK_TO_STATUS.get(m.group("mark"), "todo"),
            "text": m.group("text"),
            "note": "\n".join(note_lines).strip(),
            "note_lines": (i + 1, j),
        }
    return lines, found


def write_home(lines):
    """Replace Home.md atomically so a crash can never leave it half-written."""
    body = "\n".join(lines)
    fd, tmp = tempfile.mkstemp(dir=str(HOME_MD.parent), prefix=".board.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, HOME_MD)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _record_blocked_transition(key, old_status, new_status):
    """Stamp or clear tasks.json's blocked_since when status crosses into/out of blocked.

    Home.md has no room for a timestamp on a checkbox line, so this lives in
    tasks.json instead — the same file that already holds the other fields the
    person doesn't hand-edit. build_payload turns it into "days_blocked" so the
    board (and the scheduled refresh) can flag a task that's been stuck too long.
    """
    if old_status == new_status:
        return
    became_blocked = new_status == "blocked" and old_status != "blocked"
    left_blocked = old_status == "blocked" and new_status != "blocked"
    if not (became_blocked or left_blocked):
        return

    data = read_tasks()
    task = next((t for t in data["tasks"] if t["key"] == key), None)
    if task is None:
        return
    task["blocked_since"] = date.today().isoformat() if became_blocked else None
    write_tasks(data)


def _record_done_transition(key, old_status, new_status):
    """Stamp or clear tasks.json's done_since when status crosses into/out of done."""
    if old_status == new_status:
        return
    became_done = new_status == "done"
    left_done = old_status == "done"
    if not (became_done or left_done):
        return

    data = read_tasks()
    task = next((t for t in data["tasks"] if t["key"] == key), None)
    if task is None:
        return
    task["done_since"] = date.today().isoformat() if became_done else None
    write_tasks(data)


def _stamp_unseen_done(found):
    """Give a done_since to done tasks that have none — ticked in Obsidian, say.

    The board only learns about such a tick when it next reads Home.md, so the
    first day it sees the [x] is the best date available. A date or "unknown"
    already there is never overwritten.
    """
    data = read_tasks()
    today = date.today().isoformat()
    changed = False
    for t in data["tasks"]:
        entry = found.get(t["key"])
        if entry and entry["status"] == "done" and t.get("done_since") is None:
            t["done_since"] = today
            changed = True
    if changed:
        write_tasks(data)
    return data


def _days_since(iso):
    try:
        return (date.today() - date.fromisoformat(iso)).days
    except (TypeError, ValueError):
        return None


def apply_change(key, status=None, note=None):
    lines, found = read_home()
    if key not in found:
        return None
    entry = found[key]
    i = entry["line"]

    if status is not None:
        m = TASK_RE.match(lines[i])
        lines[i] = f"{m.group('indent')}- [{STATUS_TO_MARK[status]}] {m.group('text')}  ^{key}"

    if note is not None:
        note_start, note_end = entry["note_lines"]
        # One level deeper than the task line, so a subtask's notes stay inside it.
        indent = TASK_RE.match(lines[i]).group("indent") + "    "
        replacement = [f"{indent}- note: {l}" for l in note.split("\n") if l.strip()]
        lines[note_start:note_end] = replacement

    write_home(lines)
    if status is not None:
        _record_blocked_transition(key, entry["status"], status)
        _record_done_transition(key, entry["status"], status)
        parent = next((t.get("parent") for t in read_tasks()["tasks"] if t["key"] == key), None)
        if parent:
            sync_parent_status(parent)
    _, found = read_home()
    return found.get(key)


def derived_parent_status(child_statuses):
    """A card with subtasks is Doing if any subtask is, else To do if any is
    open, else Blocked if any is blocked, else Done once every subtask is done.
    None when nothing can be said (no subtasks, or all of them not-my-task)."""
    s = [x for x in child_statuses if x != "not_my_task"]
    if not s:
        return None
    if "doing" in s:
        return "doing"
    if "todo" in s:
        return "todo"
    if "blocked" in s:
        return "blocked"
    return "done"


def sync_parent_status(parent_key):
    """Re-derive a parent card's checkbox from its subtasks after one changed.
    A parent the person marked not-my-task is left alone."""
    data = read_tasks()
    child_keys = [t["key"] for t in data["tasks"] if t.get("parent") == parent_key]
    _, found = read_home()
    if parent_key not in found:
        return
    current = found[parent_key]["status"]
    if current == "not_my_task":
        return
    want = derived_parent_status([found[k]["status"] for k in child_keys if k in found])
    if want and want != current:
        apply_change(parent_key, status=want)


def build_payload():
    _, found = read_home()
    meta = _stamp_unseen_done(found)

    tasks = []
    for t in meta["tasks"]:
        entry = found.get(t["key"])
        status = entry["status"] if entry else t.get("status", "todo")

        days_blocked = None
        if status == "blocked" and t.get("blocked_since"):
            try:
                since = date.fromisoformat(t["blocked_since"])
                days_blocked = (date.today() - since).days
            except ValueError:
                days_blocked = None

        done_since = t.get("done_since")
        archived = False
        if status == "done":
            if done_since == DONE_DATE_UNKNOWN:
                archived = True
            else:
                days_done = _days_since(done_since)
                archived = days_done is not None and days_done >= ARCHIVE_AFTER_DAYS

        tags = t.get("tags") or []
        waiting = WAITING_TAG in tags and status in OPEN_STATUSES
        days_waiting = None
        if waiting:
            days_waiting = _days_since(t.get("waiting_since") or t.get("blocked_since"))

        tasks.append({
            **{k: t.get(k) for k in
               ("key", "title", "detail", "workstream", "priority", "due", "source", "refs")},
            "parent": t.get("parent"),
            "tags": tags,
            "status": status,
            "note": entry["note"] if entry else "",
            "in_home": entry is not None,
            "blocked_since": t.get("blocked_since"),
            "days_blocked": days_blocked,
            "stale_blocked": days_blocked is not None and days_blocked > BLOCKED_WARN_DAYS,
            "done_since": done_since,
            "archived": archived,
            "waiting_since": t.get("waiting_since"),
            "waiting": waiting,
            "days_waiting": days_waiting,
            "stale_waiting": days_waiting is not None and days_waiting > WAITING_WARN_DAYS,
        })

    order = {"high": 0, "medium": 1, "low": 2}
    tasks.sort(key=lambda t: ((t["due"] or "9999"), order.get(t["priority"], 9)))

    # Fold subtasks into their parent card. A subtask whose parent is missing
    # stays a card of its own, so nothing ever disappears from the board.
    by_key = {t["key"]: t for t in tasks}
    for t in tasks:
        t["subtasks"] = []
    top = []
    for t in tasks:
        p = by_key.get(t.get("parent"))
        if p is not None and p is not t:
            p["subtasks"].append(t)
        else:
            top.append(t)
    for t in top:
        open_subs = [s for s in t["subtasks"] if s["status"] in OPEN_STATUSES]
        # A parent counts as waiting when it is tagged itself, or when every one
        # of its open subtasks is waiting; its clock is the longest wait.
        if t["subtasks"] and not t["waiting"] and t["status"] in OPEN_STATUSES \
                and open_subs and all(s["waiting"] for s in open_subs):
            t["waiting"] = True
        if t["waiting"]:
            waits = [d for d in [t["days_waiting"]] + [s["days_waiting"] for s in open_subs]
                     if d is not None]
            t["days_waiting"] = max(waits) if waits else None
            t["stale_waiting"] = t["days_waiting"] is not None and t["days_waiting"] > WAITING_WARN_DAYS
    tasks = top

    missing = [t["key"] for t in by_key.values() if not t["in_home"]]
    return {
        "tasks": tasks,
        "meta": {k: meta[k] for k in ("week", "week_start", "week_end", "generated_from", "notes")
                 if k in meta} | {"workstreams": meta.get("workstreams", []),
                                  "workstream_colors": meta.get("workstream_colors", {}),
                                  "notices": active_notices(meta),
                                  "away": current_away(meta)},
        "source": str(HOME_MD),
        "missing": missing,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"  {fmt % args}\n")

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, payload):
        self._send(code, json.dumps(payload).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/tasks":
            try:
                self._json(200, build_payload())
            except HomeMdError as e:
                self._json(500, {"error": str(e)})
        else:
            self._json(404, {"error": "not found"})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise BoardError("invalid JSON")
        if not isinstance(body, dict):
            raise BoardError("expected a JSON object")
        return body

    def do_POST(self):
        """POST /api/notices · /api/notices/<id>/retire · /api/away · /api/workstreams[/remove]"""
        path = urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/notices":
                item, _ = add_notice(str(body.get("title", ""))[:200], str(body.get("text", ""))[:2000],
                                     issued_by=str(body.get("issued_by", ""))[:200],
                                     since=body.get("since") or None,
                                     source=str(body.get("source", ""))[:200])
            elif m := re.fullmatch(r"/api/notices/([\w-]+)/retire", path):
                item, _ = retire_notice(m.group(1), str(body.get("recorded_in", ""))[:500])
            elif path == "/api/workstreams":
                name, _ = add_workstream(str(body.get("name", "")))
                item = {"name": name}
            elif path == "/api/workstreams/remove":
                # POST, not DELETE /<name>: names like "Support / Ops" carry a slash.
                item = {"name": remove_workstream(str(body.get("name", "")))}
            elif path == "/api/away":
                item, _ = add_away(str(body.get("who", ""))[:100], body.get("from"), body.get("to"),
                                   note=str(body.get("note", ""))[:300],
                                   source=str(body.get("source", "board"))[:100])
            else:
                self._json(404, {"error": "not found"})
                return
        except BoardError as e:
            self._json(400, {"error": str(e)})
            return
        self._json(200, item)

    def do_DELETE(self):
        """DELETE /api/away/<id>"""
        m = re.fullmatch(r"/api/away/([\w-]+)", urlparse(self.path).path)
        if not m:
            self._json(404, {"error": "not found"})
            return
        try:
            self._json(200, remove_away(m.group(1)))
        except BoardError as e:
            self._json(404, {"error": str(e)})

    def do_PATCH(self):
        m = re.fullmatch(r"/api/tasks/([\w-]+)", urlparse(self.path).path)
        if not m:
            self._json(404, {"error": "not found"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid JSON"})
            return

        status = body.get("status")
        note = body.get("note")
        workstream = body.get("workstream")
        tags = body.get("tags")
        title = body.get("title")
        detail = body.get("detail")
        if title is not None:
            title = " ".join(str(title).split())[:300]
            if not title:
                self._json(400, {"error": "the title can't be empty"})
                return
        if detail is not None:
            detail = str(detail).strip()[:4000]

        if status is not None and status not in STATUS_TO_MARK:
            self._json(400, {"error": "invalid status"})
            return
        if workstream is not None:
            allowed = read_tasks().get("workstreams") or []
            if workstream not in allowed:
                self._json(400, {"error": f"workstream must be one of: {', '.join(allowed)}"})
                return
        if tags is not None:
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                self._json(400, {"error": "tags must be a list of strings"})
                return
            tags = [t.strip() for t in tags if t.strip()][:20]
        if all(v is None for v in (status, note, workstream, tags, title, detail)):
            self._json(400, {"error": "nothing to update"})
            return
        if note is not None:
            note = str(note)[:2000]

        key = m.group(1)

        if any(v is not None for v in (workstream, tags, title, detail)):
            if set_task_fields(key, workstream=workstream, tags=tags,
                               title=title, detail=detail) is None:
                self._json(404, {"error": f"no such task: {key}"})
                return

        if status is not None or note is not None:
            try:
                updated = apply_change(key, status, note)
            except HomeMdError as e:
                self._json(500, {"error": str(e)})
                return
            if updated is None:
                self._json(404, {"error": f"no ^{key} anchor in Home.md"})
                return

        payload = build_payload()
        flat = [x for t in payload["tasks"] for x in [t, *t["subtasks"]]]
        task = next((t for t in flat if t["key"] == key), None)
        if task is None:
            self._json(404, {"error": f"no such task: {key}"})
            return
        self._json(200, {k: task[k] for k in
                         ("key", "status", "note", "workstream", "tags", "title", "detail")})


def main():
    try:
        payload = build_payload()
    except HomeMdError as e:
        sys.exit(f"Cannot start: {e}")

    n = len(payload["tasks"])
    linked = sum(1 for t in payload["tasks"] if t["in_home"])
    print(f"Source of truth : {HOME_MD}")
    print(f"Tasks           : {linked} of {n} linked to Home.md")
    if payload["missing"]:
        print(f"  no anchor for : {', '.join(payload['missing'])}")
    print(f"Dashboard       : http://127.0.0.1:{PORT}")
    print("Ctrl+C to stop.\n")

    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
