#!/usr/bin/env python3
"""tgjobs: scheduled jobs for the Telegram Claude bot.

The bot runs `claude --print` once per message, so Claude's own session cron
(CronCreate) dies with the process. This file is both:

- the job store the bot polls (imported by telegram_claude_bot.py), and
- the CLI Claude calls through Bash to schedule prompts back into the chat.

A job is a prompt the bot sends to Claude at a given time, as if the user had
typed it. The reply is posted to the chat, unless it starts with `[silent]`.

CLI (the bot sets TGBOT_NAME, TGBOT_CHAT_ID, TGBOT_SESSION and TGJOBS):

  $TGJOBS add --prompt "/hq tick" --minutes 1,31      # every hour at :01 and :31
  $TGJOBS add --prompt "/hq prep 15:00" --at 14:55    # once, today
  $TGJOBS add --prompt "/hq crm 15:00" --now --session new
  $TGJOBS list [--json]
  $TGJOBS rm ID... | --match PREFIX | --all
  $TGJOBS pause [ID...] / resume [ID...]              # no ID = every job in this chat
  $TGJOBS post --file feed.json                       # post a feed (see below)
  tgjobs.py post --bot brief --file feed.json         # from outside the bot (cron)

A feed is a list of items the bot posts one message each, so the user can reply
to any of them (or tap "Read & summarize") to open a session about that item:

  {"title": "Daily Brief 2026-12-21",          # optional, shown in session context
   "header": "markdown",                       # optional first message (notifies)
   "items": [{"title": "", "url": "", "summary": "",
              "section": "", "byline": "",                 # optional
              "sources": [{"name": "", "url": ""}],         # optional
              "comments": [{"text": "", "url": ""}]}],      # optional
   "more": [same item shape]}                  # optional, one list message

Items past the first 20 move to "more". All but the header post silently.
Outside the bot, --chat defaults to the bot's first authorized user.

Options for add:
  --session KEY    session that receives the prompt. Default: the session that
                   runs the command. `new` = a fresh session whose reply starts
                   its own thread (the user replies to that message to continue).
  --button LABEL   repeatable; shown under the job's reply. A tap sends LABEL
                   to the session as a user message.
  --expires WHEN   HH:MM or `never`. Default: the end of the day (04:00).

`add` is idempotent: the same prompt in the same chat updates the existing job.

Stdlib only and Python 3.9 compatible: Claude runs it with the system python3.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import sys
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent
DAY_START_HOUR = 4                       # a "day" runs 04:00 to 04:00
ONCE_GRACE = dt.timedelta(minutes=15)    # a one-shot later than this is dropped
SILENT_MARK = "[silent]"


# ---------- time helpers ----------

def day_of(now: dt.datetime) -> dt.date:
    """The working day `now` belongs to (00:00-03:59 counts as the day before)."""
    return (now - dt.timedelta(hours=DAY_START_HOUR)).date()


def day_end(now: dt.datetime) -> dt.datetime:
    end = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    return end if now < end else end + dt.timedelta(days=1)


def next_minute_run(minutes: list[int], after: dt.datetime) -> dt.datetime:
    """First time strictly after `after` whose minute-of-hour is in `minutes`."""
    base = after.replace(second=0, microsecond=0)
    for i in range(1, 121):
        t = base + dt.timedelta(minutes=i)
        if t.minute in minutes:
            return t
    raise ValueError(f"no valid minute in {minutes}")


def _iso(t: dt.datetime | None) -> str | None:
    return t.replace(microsecond=0).isoformat() if t else None


def _parse(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s) if s else None


def describe_schedule(job: dict) -> str:
    if job.get("minutes"):
        return "every hour at " + ", ".join(f":{m:02d}" for m in job["minutes"])
    return "once at " + _parse(job["next_run"]).strftime("%H:%M")


# ---------- store ----------

class JobStore:
    """Jobs for one bot, in jobs_{name}.json. Every access takes a file lock,
    because the bot process and the CLI both write."""

    def __init__(self, bot_name: str, base: Path = BASE):
        self.path = base / f"jobs_{bot_name}.json"
        self._lock_path = base / f"jobs_{bot_name}.lock"

    @contextlib.contextmanager
    def _jobs(self):
        """Yield the job list under an exclusive lock; save it if it changed."""
        with open(self._lock_path, "w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                jobs = json.loads(self.path.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                jobs = []
            before = json.dumps(jobs, sort_keys=True)
            yield jobs
            if json.dumps(jobs, sort_keys=True) != before:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(jobs, indent=2))
                tmp.rename(self.path)

    def list(self, chat_id: int) -> list[dict]:
        with self._jobs() as jobs:
            mine = [j for j in jobs if j["chat_id"] == chat_id]
        return sorted(mine, key=lambda j: j["next_run"])

    def add(
        self,
        chat_id: int,
        session: str,
        prompt: str,
        minutes: list[int] | None = None,
        at: dt.datetime | None = None,
        expires: dt.datetime | None = None,
        buttons: list[str] | None = None,
        now: dt.datetime | None = None,
    ) -> tuple[dict, bool]:
        """Add a job, or update the job with the same prompt in this chat.
        Returns (job, created)."""
        now = now or dt.datetime.now()
        if bool(minutes) == bool(at):
            raise ValueError("give exactly one of minutes / at")
        next_run = next_minute_run(minutes, now) if minutes else at
        fields = {
            "session": session,
            "minutes": sorted(set(minutes)) if minutes else None,
            "next_run": _iso(next_run),
            "expires": _iso(expires),
            "buttons": buttons or [],
        }
        with self._jobs() as jobs:
            for job in jobs:
                if job["chat_id"] == chat_id and job["prompt"] == prompt:
                    job.update(fields)
                    return dict(job), False
            job = {
                "id": uuid.uuid4().hex[:6],
                "chat_id": chat_id,
                "prompt": prompt,
                "paused": False,
                "created": _iso(now),
            }
            job.update(fields)
            jobs.append(job)
            return dict(job), True

    def remove(
        self,
        chat_id: int,
        ids: list[str] | None = None,
        match: str | None = None,
        everything: bool = False,
    ) -> list[dict]:
        def hit(job: dict) -> bool:
            if job["chat_id"] != chat_id:
                return False
            if everything:
                return True
            if ids and job["id"] in ids:
                return True
            return bool(match) and job["prompt"].startswith(match)

        with self._jobs() as jobs:
            removed = [j for j in jobs if hit(j)]
            jobs[:] = [j for j in jobs if not hit(j)]
        return removed

    def set_paused(
        self,
        chat_id: int,
        paused: bool,
        ids: list[str] | None = None,
        now: dt.datetime | None = None,
    ) -> list[dict]:
        """Pause or resume the given jobs (all of this chat's jobs if no ids)."""
        now = now or dt.datetime.now()
        changed = []
        with self._jobs() as jobs:
            for job in jobs:
                if job["chat_id"] != chat_id or (ids and job["id"] not in ids):
                    continue
                if job["paused"] == paused:
                    continue
                job["paused"] = paused
                if not paused and job.get("minutes"):
                    job["next_run"] = _iso(next_minute_run(job["minutes"], now))
                changed.append(dict(job))
        return changed

    def take(self, chat_id: int, job_id: str) -> dict | None:
        """Return a job to run right now. A one-shot job is consumed."""
        with self._jobs() as jobs:
            for job in jobs:
                if job["chat_id"] == chat_id and job["id"] == job_id:
                    if not job.get("minutes"):
                        jobs.remove(job)
                    return dict(job)
        return None

    def pop_due(self, now: dt.datetime | None = None) -> tuple[list[dict], list[dict]]:
        """Advance the schedule. Returns (jobs to fire, jobs dropped).

        A recurring job that missed several runs (the Mac slept) fires once.
        A one-shot job more than ONCE_GRACE late is dropped, not fired.
        Expired jobs are removed.
        """
        now = now or dt.datetime.now()
        due, dropped, keep = [], [], []
        with self._jobs() as jobs:
            for job in jobs:
                expires = _parse(job.get("expires"))
                if expires and now >= expires:
                    dropped.append(dict(job))
                    continue
                next_run = _parse(job["next_run"])
                if job["paused"] or now < next_run:
                    keep.append(job)
                    continue
                if job.get("minutes"):
                    due.append(dict(job))
                    job["next_run"] = _iso(next_minute_run(job["minutes"], now))
                    keep.append(job)
                elif now - next_run > ONCE_GRACE:
                    dropped.append(dict(job))
                else:
                    due.append(dict(job))
            jobs[:] = keep
        return due, dropped


# ---------- feeds ----------

class FeedError(ValueError):
    pass


def validate_feed(feed: object) -> dict:
    """Check a feed's shape and return it with only the known fields."""
    if not isinstance(feed, dict):
        raise FeedError("feed must be a JSON object")

    def text(obj: dict, key: str, where: str, required: bool = False) -> str:
        val = obj.get(key, "")
        if val is None:
            val = ""
        if not isinstance(val, str):
            raise FeedError(f"{where}.{key} must be a string")
        if required and not val.strip():
            raise FeedError(f"{where}.{key} is required")
        return val.strip()

    def links(obj: dict, key: str, label: str, where: str) -> list:
        val = obj.get(key) or []
        if not isinstance(val, list):
            raise FeedError(f"{where}.{key} must be a list")
        out = []
        for i, link in enumerate(val):
            w = f"{where}.{key}[{i}]"
            if not isinstance(link, dict):
                raise FeedError(f"{w} must be an object")
            out.append({label: text(link, label, w, required=True), "url": text(link, "url", w)})
        return out

    def items(key: str) -> list:
        val = feed.get(key) or []
        if not isinstance(val, list):
            raise FeedError(f"{key} must be a list")
        out = []
        for i, item in enumerate(val):
            w = f"{key}[{i}]"
            if not isinstance(item, dict):
                raise FeedError(f"{w} must be an object")
            clean = {"title": text(item, "title", w, required=True)}
            for field in ("url", "summary", "section", "byline"):
                if text(item, field, w):
                    clean[field] = text(item, field, w)
            for field, label in (("sources", "name"), ("comments", "text")):
                if links(item, field, label, w):
                    clean[field] = links(item, field, label, w)
            out.append(clean)
        return out

    clean = {"title": text(feed, "title", "feed"), "header": text(feed, "header", "feed"),
             "items": items("items"), "more": items("more")}
    if not (clean["header"] or clean["items"] or clean["more"]):
        raise FeedError("feed has no header, items or more")
    return clean


class Outbox:
    """Feeds waiting to be posted, one file each in outbox_{name}/. The CLI
    writes them; the bot claims a file by renaming it, so it posts only once."""

    def __init__(self, bot_name: str, base: Path = BASE):
        self.dir = base / f"outbox_{bot_name}"

    def put(self, feed: dict, chat_id: int | None, now: dt.datetime | None = None) -> Path:
        now = now or dt.datetime.now()
        self.dir.mkdir(exist_ok=True)
        name = f"{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        tmp = self.dir / f"{name}.tmp"
        tmp.write_text(json.dumps({"chat_id": chat_id, "feed": feed}, indent=2))
        path = self.dir / f"{name}.json"
        tmp.rename(path)
        return path

    def claim(self) -> list[Path]:
        """Rename waiting feeds to .sending and return them, oldest first."""
        claimed = []
        for path in sorted(self.dir.glob("*.json")):
            target = path.with_suffix(".sending")
            try:
                path.rename(target)
            except FileNotFoundError:
                continue
            claimed.append(target)
        return claimed

    def stale(self) -> list[Path]:
        """Feeds a previous run claimed but never finished (the bot stopped)."""
        return sorted(self.dir.glob("*.sending"))


# ---------- CLI ----------

def _parse_hhmm(text: str, now: dt.datetime) -> dt.datetime:
    try:
        h, m = text.split(":")
        return now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    except ValueError:
        raise SystemExit(f"tgjobs: bad time '{text}', expected HH:MM")


def _format_job(job: dict) -> str:
    state = "paused" if job["paused"] else "next " + _parse(job["next_run"]).strftime("%H:%M")
    return f"{job['id']}  {describe_schedule(job)}  {state}  session={job['session']}  {job['prompt']}"


def _post(args: argparse.Namespace) -> int:
    bot_name = args.bot or os.environ.get("TGBOT_NAME")
    if not bot_name:
        print("tgjobs: post needs --bot (not running under the Telegram bot).", file=sys.stderr)
        return 2
    chat_id = args.chat
    if chat_id is None and os.environ.get("TGBOT_CHAT_ID") and bot_name == os.environ.get("TGBOT_NAME"):
        chat_id = int(os.environ["TGBOT_CHAT_ID"])
    try:
        if args.text is not None:
            raw = {"header": args.text}
        else:
            raw = json.loads(Path(args.file).read_text())
        feed = validate_feed(raw)
    except (OSError, json.JSONDecodeError, FeedError) as e:
        print(f"tgjobs: bad feed: {e}", file=sys.stderr)
        return 1
    path = Outbox(bot_name).put(feed, chat_id)
    print(f"queued {len(feed['items'])} item(s) + {len(feed['more'])} more for bot '{bot_name}': {path.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tgjobs", description="Scheduled jobs for the Telegram Claude bot.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add", help="schedule a prompt")
    p.add_argument("--prompt", required=True)
    when = p.add_mutually_exclusive_group(required=True)
    when.add_argument("--minutes", help="recurring: minutes of each hour, e.g. 1,31")
    when.add_argument("--at", help="once: HH:MM today")
    when.add_argument("--now", action="store_true", help="once: as soon as the session is free")
    p.add_argument("--session", help="session key, or 'new' (default: this session)")
    p.add_argument("--button", action="append", default=[], help="quick-reply button label (repeatable)")
    p.add_argument("--expires", help="HH:MM or 'never' (default: end of day, 04:00)")

    p = sub.add_parser("list", help="list this chat's jobs")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("rm", help="delete jobs")
    p.add_argument("ids", nargs="*")
    p.add_argument("--match", help="delete jobs whose prompt starts with this text")
    p.add_argument("--all", action="store_true")

    for name in ("pause", "resume"):
        p = sub.add_parser(name, help=f"{name} jobs (no ID = all)")
        p.add_argument("ids", nargs="*")

    p = sub.add_parser("post", help="post a feed of items, one message each")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--file", help="feed JSON file (see tgjobs.py docstring)")
    src.add_argument("--text", help="post a single markdown message instead")
    p.add_argument("--bot", help="bot name (default: $TGBOT_NAME)")
    p.add_argument("--chat", type=int, help="chat id (default: $TGBOT_CHAT_ID, else the bot's first user)")

    args = ap.parse_args(argv)

    if args.cmd == "post":
        return _post(args)

    bot_name = os.environ.get("TGBOT_NAME")
    chat = os.environ.get("TGBOT_CHAT_ID")
    if not bot_name or not chat:
        print("tgjobs: not running under the Telegram bot (TGBOT_NAME / TGBOT_CHAT_ID not set).", file=sys.stderr)
        return 2
    chat_id = int(chat)
    store = JobStore(bot_name)
    now = dt.datetime.now()

    if args.cmd == "add":
        minutes = at = None
        if args.minutes:
            try:
                minutes = [int(x) for x in args.minutes.split(",")]
            except ValueError:
                minutes = []
            if not minutes or any(not 0 <= m <= 59 for m in minutes):
                print(f"tgjobs: bad --minutes '{args.minutes}', expected e.g. 1,31", file=sys.stderr)
                return 2
        elif args.now:
            at = now
        else:
            at = _parse_hhmm(args.at, now)
            if at <= now:
                print(f"tgjobs: {args.at} has already passed. Run it now instead (or use --now).", file=sys.stderr)
                return 1
        if args.expires == "never":
            expires = None
        elif args.expires:
            expires = _parse_hhmm(args.expires, now)
            if expires <= now:
                expires += dt.timedelta(days=1)
        else:
            expires = day_end(now)
        session = args.session or os.environ.get("TGBOT_SESSION") or "main"
        job, created = store.add(chat_id, session, args.prompt, minutes, at, expires, args.button, now)
        print(("added  " if created else "exists, updated  ") + _format_job(job))

    elif args.cmd == "list":
        jobs = store.list(chat_id)
        if args.json:
            print(json.dumps(jobs, indent=2))
        elif not jobs:
            print("no jobs")
        else:
            print("\n".join(_format_job(j) for j in jobs))

    elif args.cmd == "rm":
        if not (args.ids or args.match or args.all):
            print("tgjobs: rm needs an ID, --match PREFIX or --all", file=sys.stderr)
            return 2
        removed = store.remove(chat_id, args.ids, args.match, args.all)
        print(f"removed {len(removed)}: " + ", ".join(j["prompt"] for j in removed) if removed else "removed 0")

    else:
        changed = store.set_paused(chat_id, args.cmd == "pause", args.ids or None, now)
        verb = "paused" if args.cmd == "pause" else "resumed"
        print(f"{verb} {len(changed)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
