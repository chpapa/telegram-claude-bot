#!/usr/bin/env python3
"""Telegram bot that forwards messages to Claude Code CLI.

Supports multiple bot instances running in a single process, each with its own
token, authorized users, working directory, and independent sessions.
Configuration is read from bots_config.yaml.
"""

import asyncio
import datetime as dt
import html as html_mod
import json
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path

import yaml
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    ReplyParameters,
    Update,
)
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import tgjobs

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs every request URL at INFO, and the URL holds the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# --- Markdown to Telegram HTML (module-level, no per-bot state) ---

def _extract_tables(text: str) -> tuple[str, list[str]]:
    """Detect markdown tables (consecutive lines with |) and replace with placeholders."""
    lines = text.split("\n")
    tables: list[str] = []
    result_lines: list[str] = []
    i = 0

    while i < len(lines):
        if "|" in lines[i]:
            # Collect consecutive lines containing |
            table_lines: list[str] = []
            while i < len(lines) and "|" in lines[i]:
                table_lines.append(lines[i])
                i += 1

            # It's a real table if there's a separator row like |---|---|
            has_separator = any(
                re.match(r"^[\s|:\-]+$", line) and "--" in line
                for line in table_lines
            )
            if has_separator and len(table_lines) >= 2:
                idx = len(tables)
                tables.append("\n".join(table_lines))
                result_lines.append(f"\x00TBL{idx}\x00")
            else:
                result_lines.extend(table_lines)
        else:
            result_lines.append(lines[i])
            i += 1

    return "\n".join(result_lines), tables


def markdown_to_telegram_html(text: str) -> str:
    """Best-effort conversion of standard markdown to Telegram-compatible HTML."""
    # 1. Extract fenced code blocks to protect their contents
    code_blocks: list[str] = []

    def _save_code_block(m: re.Match) -> str:
        idx = len(code_blocks)
        code_blocks.append(m.group(1))
        return f"\x00CB{idx}\x00"

    text = re.sub(r"```\w*\n?(.*?)```", _save_code_block, text, flags=re.DOTALL)

    # 2. Extract markdown tables
    text, tables = _extract_tables(text)

    # 3. Extract inline code
    inline_codes: list[str] = []

    def _save_inline(m: re.Match) -> str:
        idx = len(inline_codes)
        inline_codes.append(m.group(1))
        return f"\x00IC{idx}\x00"

    text = re.sub(r"`([^`\n]+)`", _save_inline, text)

    # 4. Escape HTML entities in the remaining text
    text = html_mod.escape(text)

    # 5. Headers → bold (# Heading)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)

    # 6. Bold: **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)

    # 7. Italic: *text* or _text_ (not mid-word underscores like file_name)
    text = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", text)

    # 8. Strikethrough: ~~text~~
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # 9. Links: [text](url)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)

    # 10. Restore protected blocks (HTML-escaped)
    for i, code in enumerate(code_blocks):
        text = text.replace(f"\x00CB{i}\x00", f"<pre>{html_mod.escape(code)}</pre>")

    for i, table in enumerate(tables):
        text = text.replace(f"\x00TBL{i}\x00", f"<pre>{html_mod.escape(table)}</pre>")

    for i, code in enumerate(inline_codes):
        text = text.replace(f"\x00IC{i}\x00", f"<code>{html_mod.escape(code)}</code>")

    return text


# --- Typing indicator (module-level, no per-bot state) ---

async def send_typing_loop(chat) -> None:
    """Send typing action every 5 seconds until cancelled."""
    try:
        while True:
            await chat.send_action("typing")
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass


# --- Tool labels (module-level, no per-bot state) ---

_TOOL_LABELS = {
    "Bash": "Running command",
    "Read": "Reading file",
    "Write": "Writing file",
    "Edit": "Editing file",
    "Glob": "Searching files",
    "Grep": "Searching code",
    "WebFetch": "Fetching web page",
    "WebSearch": "Searching the web",
    "Task": "Running sub-task",
}

STATUS_THROTTLE_SECS = 8
MAX_DETAIL_LEN = 120


def _tool_detail(tool_name: str, tool_input: dict) -> str:
    """Extract a short description from tool input for status messages."""
    detail = ""
    if tool_name == "Bash":
        detail = tool_input.get("command", "")
    elif tool_name in ("Read", "Write", "Edit"):
        detail = tool_input.get("file_path", "")
    elif tool_name == "Glob":
        detail = tool_input.get("pattern", "")
    elif tool_name == "Grep":
        detail = tool_input.get("pattern", "")
    elif tool_name in ("WebFetch", "WebSearch"):
        detail = tool_input.get("url", "") or tool_input.get("query", "")
    if len(detail) > MAX_DETAIL_LEN:
        detail = detail[:MAX_DETAIL_LEN] + "…"
    return detail


# --- Message sending (module-level, no per-bot state) ---

MAX_MSG_LEN = 4096


def _split_text(text: str) -> list[str]:
    """Split text into chunks that fit Telegram's message limit."""
    if len(text) <= MAX_MSG_LEN:
        return [text]

    chunks = []
    remaining = text
    while remaining:
        if len(remaining) <= MAX_MSG_LEN:
            chunks.append(remaining)
            break

        split_at = MAX_MSG_LEN
        for sep in ["\n\n", "\n", " "]:
            idx = remaining.rfind(sep, 0, MAX_MSG_LEN)
            if idx > 0:
                split_at = idx + len(sep)
                break

        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]

    return [c for c in chunks if c.strip()]


NETWORK_RETRY_DELAYS = [2, 5, 10]


async def _retry_on_network_error(coro_factory, retries=NETWORK_RETRY_DELAYS, retry_timeout=False):
    """Call coro_factory() and retry on network errors with backoff.

    Args:
        retry_timeout: If False (default), don't retry on TimedOut since the
            server may have already processed the request (e.g. message sent
            but response timed out). Set True for idempotent reads like
            get_file/download where retrying is safe.
    """
    last_err = None
    for attempt, delay in enumerate([0] + list(retries)):
        if delay:
            await asyncio.sleep(delay)
        try:
            return await coro_factory()
        except TimedOut as e:
            if not retry_timeout:
                raise  # don't retry — server may have processed it
            last_err = e
            logger.warning(f"Timeout (attempt {attempt + 1}): {e}")
        except NetworkError as e:
            last_err = e
            logger.warning(f"Network error (attempt {attempt + 1}): {e}")
    raise last_err


async def send_long_message(
    bot,
    chat_id: int,
    text: str,
    quote_id: int | None = None,
    quote_all: bool = False,
    reply_markup=None,
) -> list[Message]:
    """Send a message with markdown→HTML formatting, falling back to plain text.

    quote_id is the message to quote: the first chunk quotes it, or every chunk
    when quote_all is set. reply_markup goes on the last chunk. Returns the sent
    messages so callers can record their IDs for session routing.
    """
    chunks = _split_text(text)
    sent_msgs: list[Message] = []

    for i, chunk in enumerate(chunks):
        html_chunk = markdown_to_telegram_html(chunk)
        use_reply = quote_id is not None and (quote_all or i == 0)
        rp = ReplyParameters(message_id=quote_id, allow_sending_without_reply=True) if use_reply else None
        markup = reply_markup if i == len(chunks) - 1 else None
        try:
            sent = await _retry_on_network_error(
                lambda c=html_chunk, r=rp, m=markup: bot.send_message(
                    chat_id, c, parse_mode="HTML", reply_parameters=r, reply_markup=m
                )
            )
        except NetworkError:
            logger.warning("HTML send failed after retries, trying plain text")
            try:
                sent = await _retry_on_network_error(
                    lambda c=chunk, r=rp, m=markup: bot.send_message(
                        chat_id, c, reply_parameters=r, reply_markup=m
                    )
                )
            except NetworkError:
                raise NetworkError(
                    "Claude finished but the reply could not be delivered (network error). Please resend your message."
                )
        except Exception:
            logger.warning("HTML send failed, falling back to plain text")
            sent = await bot.send_message(chat_id, chunk, reply_parameters=rp, reply_markup=markup)
        sent_msgs.append(sent)

    return sent_msgs


async def _check_busy(lock: asyncio.Lock, update: Update, session_key: str | None = None) -> bool:
    """Return True and notify user if lock is held; caller should return immediately."""
    if lock.locked():
        if session_key:
            await update.message.reply_text(f"Session {session_key} is still processing. Please wait.")
        else:
            await update.message.reply_text("Still processing the previous message. Please wait.")
        return True
    return False


async def _download_to_disk(tg_obj, save_path: Path, update: Update, noun: str) -> bool:
    """Download tg_obj to save_path. Returns False and notifies user on NetworkError."""
    try:
        file = await _retry_on_network_error(tg_obj.get_file, retry_timeout=True)
        await _retry_on_network_error(lambda: file.download_to_drive(save_path), retry_timeout=True)
        return True
    except NetworkError:
        await update.message.reply_text(
            f"Could not download your {noun} (network error). Please resend it."
        )
        return False


# --- Bot commands list ---

BOT_COMMANDS = [
    ("start", "Show help"),
    ("new", "Start a fresh session"),
    ("session", "Show current session ID"),
    ("jobs", "List and control scheduled jobs"),
]

TGJOBS_PATH = Path(__file__).parent / "tgjobs.py"

# Appended to every Claude call. Skills keep their own Telegram sections, but
# Claude tends to follow a skill's main steps (CronCreate, background agents)
# and miss them, so the bot states the runtime rules up front.
TELEGRAM_SYSTEM_PROMPT = """\
You are running under a Telegram bot. Each user message starts a new one-shot \
`claude --print` process that exits when you reply. Nothing survives between turns:
- Session cron (CronCreate, CronList, CronDelete) is unavailable. To schedule or \
repeat a prompt, or to list or cancel scheduled prompts, run `"$TGJOBS"` with Bash \
(`"$TGJOBS" --help`). When a skill says CronCreate/CronList/CronDelete, use the \
`$TGJOBS` equivalent; never tell the user scheduling is impossible.
- Background agents and SendMessage do not outlive the turn. Run subagents in the \
foreground; to hand work to another session use `"$TGJOBS" add --now --session KEY|new`.
- If a skill has a "Telegram" section, it overrides the skill's other steps.
- AskUserQuestion is unavailable. When you ask the user to pick one option, end \
the reply with `<buttons>First|Second|Third</buttons>` (2 to 4 short labels, \
recommended first). Each becomes a tap-to-answer button that sends its label \
back to you as the user's reply. List the options in the text too; skip the \
tag for open or multi-select questions."""

BUTTONS_RE = re.compile(r"<buttons>(.*?)</buttons>\s*$", re.DOTALL)
MAX_BUTTONS = 6
MAX_BUTTON_LEN = 60


def extract_buttons(text: str) -> tuple[str, list[str]]:
    """Strip a trailing <buttons>a|b|c</buttons> tag and return (text, labels)."""
    m = BUTTONS_RE.search(text)
    if not m:
        return text, []
    labels = [b.strip()[:MAX_BUTTON_LEN] for b in m.group(1).split("|")]
    labels = list(dict.fromkeys(b for b in labels if b))[:MAX_BUTTONS]
    return text[: m.start()].rstrip(), labels


# --- Feeds (tgjobs post): one message per item, each a thread to reply to ---

FEED_MAX_ITEMS = 20          # items past this go into the "more" message
FEED_SEND_GAP = 1.1          # seconds between messages; Telegram allows ~1/s per chat
FEED_KEEP = 300              # feed messages remembered per chat, for replies
FEED_SUMMARIZE_LABEL = "📖 Read & summarize"
FEED_SUMMARIZE_PROMPT = (
    "Read the full article at {url} (WebFetch, or curl if that is blocked) and "
    "summarize it for me: the key points, anything new or surprising, and why it "
    "matters for my work. Keep it short enough to read on a phone."
)
FEED_DEDUP_DAYS = 7          # skip items whose link this chat got in the last N days
_FEED_MAX_TEXT = 3500        # leave room under Telegram's 4096 for markup


def _esc(text: str) -> str:
    return html_mod.escape(text, quote=False)


def _href(url: str) -> str:
    return html_mod.escape(url, quote=True)


def _link(label: str, url: str) -> str:
    return f'<a href="{_href(url)}">{_esc(label)}</a>' if url else _esc(label)


_TRACKING_PARAMS = re.compile(r"^(utm_\w+|ref|ref_src|fbclid|gclid|mc_cid|mc_eid)$", re.I)


def normalize_url(url: str) -> str:
    """A link's identity for de-duplication: no scheme, www, fragment,
    tracking parameters or trailing slash; host in lower case."""
    from urllib.parse import parse_qsl, urlencode, urlsplit
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = parts.netloc.lower().removeprefix("www.")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING_PARAMS.match(k)])
    return f"{host}{parts.path.rstrip('/')}" + (f"?{query}" if query else "")


def render_feed_item(item: dict) -> tuple[str, str]:
    """(Telegram HTML, plain text for Claude's context) for one feed item."""
    def build(with_comments: bool) -> str:
        # Kept short for a phone: title link, byline, summary, comments. Section
        # and sources stay in the plain text Claude gets when the user replies.
        parts = [f"<b>{_link(item['title'], item.get('url', ''))}</b>"]
        if item.get("byline"):
            parts.append(f"<i>{_esc(item['byline'])}</i>")
        if item.get("summary"):
            parts.append("\n" + markdown_to_telegram_html(item["summary"]))
        if with_comments and item.get("comments"):
            parts.append("")
            for c in item["comments"]:
                link = f" {_link('↗', c['url'])}" if c.get("url") else ""
                parts.append(f"💬 {_esc(c['text'])}{link}")
        return "\n".join(parts)

    html = build(True)
    if len(html) > _FEED_MAX_TEXT:
        html = build(False)
    if len(html) > _FEED_MAX_TEXT:
        html = f"<b>{_link(item['title'], item.get('url', ''))}</b>\n\n{_esc(item.get('summary', '')[:3000])}"

    plain = [f"Title: {item['title']}"]
    for label, key in (("Section", "section"), ("URL", "url"), ("By", "byline"), ("Summary", "summary")):
        if item.get(key):
            plain.append(f"{label}: {item[key]}")
    if item.get("comments"):
        plain.append("Notable comments:")
        plain += [f"- {c['text']} ({c.get('url', '')})" for c in item["comments"]]
    if item.get("sources"):
        plain.append("Sources: " + ", ".join(f"{s['name']} ({s.get('url', '')})" for s in item["sources"]))
    return html, "\n".join(plain)


def render_feed_more(items: list[dict], title: str) -> tuple[list[str], str]:
    """(HTML chunks, plain text) for the single message listing the overflow."""
    lines = [f"<b>📚 More from {_esc(title or 'this feed')}</b>"]
    plain = [f"More items from {title or 'this feed'}:"]
    section = None
    for n, item in enumerate(items, 1):
        if item.get("section", "") != section:
            section = item.get("section", "")
            if section:
                lines += ["", f"<b>{_esc(section)}</b>"]
        lines.append(f"{n}. {_link(item['title'], item.get('url', ''))}")
        plain.append(f"{n}. {item['title']} ({item.get('url', '')})"
                     + (f" — {item['summary']}" if item.get("summary") else ""))
    return _split_text("\n".join(lines)), "\n".join(plain)
SCHEDULER_POLL_SECS = 5


# --- BotInstance ---

def _is_unknown_session_error(result: str) -> bool:
    """True if a call_claude error says --resume named a session the CLI has
    no record of (as opposed to a transient API or network failure)."""
    return result.startswith("Claude error") and "No conversation found with session ID" in result


class BotInstance:
    """Encapsulates all per-bot state and handlers."""

    DEFAULT_ALLOWED_TOOLS = (
        "Bash,Read,Write,Edit,Glob,Grep,WebFetch,WebSearch,Skill,Task"
    )

    def __init__(
        self,
        name: str,
        token: str,
        authorized_user_ids: set[int],
        working_dir: str,
        claude_bin: str = "claude",
        claude_timeout: int = 300,
        allowed_tools: str = DEFAULT_ALLOWED_TOOLS,
        verbose: bool = True,
        multi_session: bool = False,
        daily_session: bool = False,
        default_chat_id: int | None = None,
    ):
        self.name = name
        self.token = token
        self.authorized_user_ids = authorized_user_ids
        self.working_dir = working_dir
        self.claude_bin = claude_bin
        self.claude_timeout = claude_timeout
        self.allowed_tools = allowed_tools
        self.verbose = verbose
        self.multi_session = multi_session
        self.daily_session = daily_session
        self.default_chat_id = default_chat_id   # where a feed posted from outside the bot goes

        base = Path(__file__).parent
        self.sessions_file = base / f"sessions_{name}.json"
        self.downloads_dir = base / f"downloads_{name}"
        self.downloads_dir.mkdir(exist_ok=True)

        self._session_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._telegram_to_claude_cmd: dict[str, str] = {}
        self._sessions: dict | None = None
        self._app: Application | None = None

        self.jobs = tgjobs.JobStore(name, base)
        self.outbox = tgjobs.Outbox(name, base)
        self.feed_file = base / f"feed_{name}.json"
        self._feed: dict | None = None
        self._feed_lock = asyncio.Lock()      # one feed at a time, so feeds don't interleave
        self._running_jobs: set[str] = set()
        self._job_held: set[tuple[int, str]] = set()   # session locks held by a scheduled job
        self._tasks: set[asyncio.Task] = set()
        self._sched_task: asyncio.Task | None = None

        self._log = logging.getLogger(f"{__name__}.{name}")

    # --- Session persistence ---

    def get_session_lock(self, chat_id: int, session_key: str | None) -> asyncio.Lock:
        return self._session_locks.setdefault((chat_id, session_key or "_"), asyncio.Lock())

    def load_sessions(self) -> dict:
        try:
            return json.loads(self.sessions_file.read_text())
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, OSError):
            self._log.warning("Failed to read sessions file, starting fresh")
            return {}

    def save_sessions(self, sessions: dict) -> None:
        tmp = self.sessions_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(sessions, indent=2))
        tmp.rename(self.sessions_file)

    def _cached_sessions(self) -> dict:
        if self._sessions is None:
            self._sessions = self.load_sessions()
            if self.multi_session:
                # Migrate old single-session format: {"chat_id": "uuid-string"}
                migrated = False
                for chat_id, val in list(self._sessions.items()):
                    if isinstance(val, str):
                        self._sessions[chat_id] = {
                            "sessions": {"s0": val},
                            "active": "s0",
                            "next_key": 1,
                            "msg_map": {},
                        }
                        migrated = True
                if migrated:
                    self.save_sessions(self._sessions)
        return self._sessions

    # --- Single-session methods (used when multi_session=False) ---

    def get_session_id(self, chat_id: int) -> str | None:
        return self._cached_sessions().get(str(chat_id))

    def set_session_id(self, chat_id: int, session_id: str) -> None:
        sessions = self._cached_sessions()
        sessions[str(chat_id)] = session_id
        self.save_sessions(sessions)

    def clear_session(self, chat_id: int) -> None:
        sessions = self._cached_sessions()
        sessions.pop(str(chat_id), None)
        self.save_sessions(sessions)
        self._session_locks.pop((chat_id, "_"), None)

    # --- Multi-session methods (used when multi_session=True) ---

    def _get_chat_data(self, chat_id: int) -> dict:
        """Return per-chat multi-session data, creating default if absent."""
        sessions = self._cached_sessions()
        key = str(chat_id)
        if key not in sessions:
            sessions[key] = {
                "sessions": {"s0": None},
                "active": "s0",
                "next_key": 1,
                "msg_map": {},
            }
        return sessions[key]

    def _flush_sessions(self) -> None:
        if self._sessions is not None:
            self.save_sessions(self._sessions)

    def create_new_session(self, chat_id: int, activate: bool = True) -> str:
        """Allocate a new session key and return it. With activate, plain
        (non-reply) messages go to it from now on."""
        data = self._get_chat_data(chat_id)
        n = data["next_key"]
        key = f"s{n}"
        data["sessions"][key] = None
        data["next_key"] = n + 1
        if activate:
            data["active"] = key
            data["active_day"] = tgjobs.day_of(dt.datetime.now()).isoformat()
        self._flush_sessions()
        return key

    def session_for_bot_message(self, chat_id: int, msg_id: int) -> str:
        """Session a bot message belongs to; the active session if unknown."""
        data = self._get_chat_data(chat_id)
        return data["msg_map"].get(str(msg_id), data["active"])

    def resolve_session_key(self, chat_id: int, message) -> str:
        """Determine which session key to use for an incoming message.

        If the message is a reply to a known bot message, use the session
        associated with that bot message. Otherwise use the active session.
        """
        data = self._get_chat_data(chat_id)
        if message.reply_to_message:
            reply_id = str(message.reply_to_message.message_id)
            if reply_id in data["msg_map"]:
                return data["msg_map"][reply_id]
        if self.daily_session:
            # First plain message of a new day starts a fresh active session,
            # so a day-scoped assistant does not resume yesterday's context.
            today = tgjobs.day_of(dt.datetime.now()).isoformat()
            if data.get("active_day") != today:
                if data["sessions"].get(data["active"]):
                    return self.create_new_session(chat_id)
                data["active_day"] = today
                self._flush_sessions()
        return data["active"]

    def record_bot_message(self, chat_id: int, msg_id: int, session_key: str) -> None:
        """Record that a bot message belongs to a session; prune to last 5 per session."""
        data = self._get_chat_data(chat_id)
        msg_map = data["msg_map"]
        msg_map[str(msg_id)] = session_key
        # Keep only the 5 most recent message IDs per session key
        session_msgs: dict[str, list[int]] = {}
        for mid, sk in msg_map.items():
            session_msgs.setdefault(sk, []).append(int(mid))
        pruned: dict[str, str] = {}
        for sk, mids in session_msgs.items():
            for mid in sorted(mids)[-5:]:
                pruned[str(mid)] = sk
        data["msg_map"] = pruned
        self._flush_sessions()

    def get_session_uuid(self, chat_id: int, session_key: str) -> str | None:
        """Return the Claude session UUID for a session key, or None if not started."""
        return self._get_chat_data(chat_id)["sessions"].get(session_key)

    def set_session_uuid(self, chat_id: int, session_key: str, uuid: str | None) -> None:
        """Store (or clear) the Claude session UUID for a session key."""
        data = self._get_chat_data(chat_id)
        data["sessions"][session_key] = uuid
        self._flush_sessions()

    # --- Claude CLI ---

    async def call_claude(
        self, message: str, session_id: str | None = None, chat=None, env: dict | None = None
    ) -> tuple[str, str | None]:
        """Call Claude CLI with streaming output and return (response_text, session_id).

        With chat=None the call is silent: no typing indicator, no tool status.
        """
        args = [
            self.claude_bin,
            "--print",
            message,
            "--output-format", "stream-json",
            "--verbose",
            "--allowedTools", self.allowed_tools,
            "--disallowedTools", "AskUserQuestion,EnterPlanMode,ExitPlanMode,CronCreate,CronList,CronDelete",
            "--append-system-prompt", TELEGRAM_SYSTEM_PROMPT,
        ]
        if session_id:
            args.extend(["--resume", session_id])

        self._log.info(f"Calling Claude (session={session_id or 'new'})")

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.working_dir,
            env={**os.environ, **(env or {})},
        )

        typing_task = None
        if chat:
            typing_task = asyncio.create_task(send_typing_loop(chat))

        result_text = ""
        new_session_id = session_id
        last_status_time = 0.0
        deadline = time.monotonic() + self.claude_timeout

        async def _process_line(raw: bytes) -> None:
            nonlocal result_text, new_session_id, last_status_time
            line = raw.decode().strip()
            if not line:
                return
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                return

            msg_type = data.get("type")

            if "session_id" in data:
                new_session_id = data["session_id"]

            if msg_type == "assistant":
                content = data.get("message", {}).get("content", [])
                for block in content:
                    if self.verbose and block.get("type") == "tool_use" and chat:
                        tool_name = block.get("name", "unknown")
                        now = time.monotonic()
                        if now - last_status_time >= STATUS_THROTTLE_SECS:
                            label = _TOOL_LABELS.get(tool_name, f"Using {tool_name}")
                            detail = _tool_detail(tool_name, block.get("input", {}))
                            status = f"⏳ {label}..."
                            if detail:
                                status += f"\n<code>{html_mod.escape(detail)}</code>"
                            try:
                                await chat.send_message(status, parse_mode="HTML")
                                last_status_time = now
                            except Exception:
                                pass

            elif msg_type == "result":
                result_text = data.get("result", "")

        buf = b""
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    await proc.communicate()
                    return (
                        f"Claude timed out after {self.claude_timeout}s. Try a simpler request.",
                        session_id,
                    )

                try:
                    chunk = await asyncio.wait_for(
                        proc.stdout.read(1024 * 1024), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    return (
                        f"Claude timed out after {self.claude_timeout}s. Try a simpler request.",
                        session_id,
                    )

                if not chunk:  # EOF
                    break

                buf += chunk

                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    await _process_line(raw_line)

            # Process any remaining data in buffer (last line without trailing \n)
            if buf.strip():
                await _process_line(buf)

            await proc.wait()

        finally:
            if typing_task:
                typing_task.cancel()
                try:
                    await typing_task
                except (asyncio.CancelledError, Exception):
                    pass  # typing task cleanup — ignore any error

        if proc.returncode != 0:
            stderr_text = (await proc.stderr.read()).decode().strip()
            self._log.error(f"Claude exited with code {proc.returncode}: {stderr_text}")
            return (
                f"Claude error (exit code {proc.returncode}):\n{stderr_text[:500]}",
                session_id,
            )

        if not result_text:
            stderr_text = (await proc.stderr.read()).decode().strip()
            self._log.warning(
                f"Claude returned empty result (exit code {proc.returncode}). "
                f"stderr: {stderr_text[:500]}"
            )
            return "Claude returned an empty response.", new_session_id

        return result_text, new_session_id

    async def call_claude_with_retry(
        self, message: str, chat_id: int, session_key: str | None = None, chat=None
    ) -> tuple[str, str | None]:
        """Call Claude with session resume, retry without session if it fails.

        In multi_session mode, session_key selects which session to use.
        In single-session mode, session_key is ignored and the flat per-chat
        session is used.
        """
        # Lets Claude schedule prompts back into this chat (see tgjobs.py).
        env = {
            "TGBOT_NAME": self.name,
            "TGBOT_CHAT_ID": str(chat_id),
            "TGBOT_SESSION": session_key or "main",
            "TGJOBS": str(TGJOBS_PATH),
        }
        # Only a session id the CLI no longer knows is worth a fresh retry: it
        # fails before the prompt runs, so nothing is executed twice. Any other
        # failure (overload, usage limit, network) keeps the stored id, so the
        # next message still resumes the conversation.
        if self.multi_session:
            session_uuid = self.get_session_uuid(chat_id, session_key)
            result, new_uuid = await self.call_claude(message, session_uuid, chat=chat, env=env)
            if session_uuid and _is_unknown_session_error(result):
                self._log.info(
                    f"Session {session_uuid} unknown to Claude; retrying without it "
                    f"for key={session_key} in chat {chat_id}"
                )
                result, new_uuid = await self.call_claude(message, None, chat=chat, env=env)
                if not new_uuid:
                    # The old id is dead either way; don't resume it again.
                    self.set_session_uuid(chat_id, session_key, None)
            if new_uuid:
                self.set_session_uuid(chat_id, session_key, new_uuid)
            return result, new_uuid
        else:
            session_id = self.get_session_id(chat_id)
            result, new_session_id = await self.call_claude(message, session_id, chat=chat, env=env)
            if session_id and _is_unknown_session_error(result):
                self._log.info(
                    f"Session {session_id} unknown to Claude; retrying without it "
                    f"for chat {chat_id}"
                )
                result, new_session_id = await self.call_claude(message, None, chat=chat, env=env)
                if not new_session_id:
                    # The old id is dead either way; don't resume it again.
                    self.clear_session(chat_id)
            if new_session_id:
                self.set_session_id(chat_id, new_session_id)
            return result, new_session_id

    async def _invoke_claude(
        self, chat, chat_id: int, text: str, session_key: str | None = None, quote_id: int | None = None
    ) -> None:
        """Call Claude and send the response."""
        result, _ = await self.call_claude_with_retry(text, chat_id, session_key, chat=chat)
        await self._deliver(chat_id, result, session_key, quote_id=quote_id)

    async def _deliver(
        self,
        chat_id: int,
        text: str,
        session_key: str | None,
        quote_id: int | None = None,
        buttons: list[str] | None = None,
    ) -> None:
        """Send a Claude response and record the bot messages for session routing."""
        text, asked = extract_buttons(text)
        buttons = list(dict.fromkeys([*(buttons or []), *asked]))
        markup = None
        if buttons:
            keys = [InlineKeyboardButton(label, callback_data=f"say:{i}") for i, label in enumerate(buttons)]
            # Short pairs fit side by side; otherwise one per row so phones don't truncate.
            if len(keys) <= 2 and all(len(b) <= 16 for b in buttons):
                rows = [keys]
            else:
                rows = [[k] for k in keys]
            markup = InlineKeyboardMarkup(rows)
        sent = await send_long_message(
            self._app.bot, chat_id, text,
            quote_id=quote_id, quote_all=not self.multi_session, reply_markup=markup,
        )
        if self.multi_session and sent:
            # First chunk is what the user usually replies to; the last one carries the buttons.
            for msg in {sent[0].message_id: sent[0], sent[-1].message_id: sent[-1]}.values():
                self.record_bot_message(chat_id, msg.message_id, session_key)

    async def _run_with_lock(self, update: Update, chat_id: int, text: str) -> None:
        """Acquire the appropriate lock and invoke Claude."""
        reply = update.message.reply_to_message
        feed_msg = reply.message_id if reply and self._feed_entry(chat_id, reply.message_id) else None
        if feed_msg:
            session_key = self._feed_session(chat_id, feed_msg)
        else:
            session_key = self.resolve_session_key(chat_id, update.message) if self.multi_session else None
        lock = self.get_session_lock(chat_id, session_key)
        # A scheduled job holding the session is not the user's doing: queue
        # behind it instead of telling them to wait.
        if (chat_id, session_key or "_") not in self._job_held:
            if await _check_busy(lock, update, session_key):
                return
        async with lock:
            if feed_msg:
                text = self._feed_prompt(chat_id, feed_msg, session_key, text)
            await self._invoke_claude(
                update.message.chat, chat_id, text, session_key, quote_id=update.message.message_id
            )

    # --- Scheduled jobs (see tgjobs.py) ---

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _scheduler_loop(self) -> None:
        while True:
            await asyncio.sleep(SCHEDULER_POLL_SECS)
            try:
                due, dropped = self.jobs.pop_due()
            except Exception:
                self._log.exception("Scheduler: could not read jobs")
                continue
            for job in dropped:
                self._log.info(f"Job {job['id']} ({job['prompt']!r}) expired or too late, dropped")
            for job in due:
                self._spawn(self._run_job(job))
            try:
                feeds = self.outbox.claim() if self.outbox.dir.is_dir() else []
            except Exception:
                self._log.exception("Scheduler: could not read the outbox")
                feeds = []
            for path in feeds:
                self._spawn(self._post_feed(path))

    # --- Feeds (see tgjobs.py post) ---

    def _feed_store(self) -> dict:
        """{chat_id: {msg_id: entry}} for feed messages, kept in feed_{name}.json."""
        if self._feed is None:
            try:
                self._feed = json.loads(self.feed_file.read_text())
            except FileNotFoundError:
                self._feed = {}
            except (json.JSONDecodeError, OSError):
                self._log.warning("Failed to read feed file, starting fresh")
                self._feed = {}
        return self._feed

    def _save_feed_store(self) -> None:
        tmp = self.feed_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._feed_store(), indent=2))
        tmp.rename(self.feed_file)

    def _remember_feed_message(self, chat_id: int, msg_id: int, title: str, text: str, url: str = "") -> None:
        chat = self._feed_store().setdefault(str(chat_id), {})
        chat[str(msg_id)] = {"feed": title, "text": text, "url": url, "session": None, "opened": False}
        for old in sorted(chat, key=int)[:-FEED_KEEP]:
            del chat[old]
        self._save_feed_store()

    def _sent_links(self, chat_id: int) -> dict:
        """{normalized url: date sent} for this chat, pruned to FEED_DEDUP_DAYS."""
        links = self._feed_store().setdefault("sent_links", {}).setdefault(str(chat_id), {})
        cutoff = (dt.date.today() - dt.timedelta(days=FEED_DEDUP_DAYS)).isoformat()
        for url in [u for u, day in links.items() if day < cutoff]:
            del links[url]
        return links

    def _drop_recent_links(self, chat_id: int, items: list[dict]) -> tuple[list[dict], list[dict]]:
        """Split items into (new, repeats): a repeat's link was sent recently,
        or earlier in this same feed."""
        seen = set(self._sent_links(chat_id))
        new, repeats = [], []
        for item in items:
            key = normalize_url(item["url"]) if item.get("url") else None
            if key and key in seen:
                repeats.append(item)
                continue
            if key:
                seen.add(key)
            new.append(item)
        return new, repeats

    def _mark_links_sent(self, chat_id: int, items: list[dict]) -> None:
        links = self._sent_links(chat_id)
        today = dt.date.today().isoformat()
        for item in items:
            if item.get("url"):
                links[normalize_url(item["url"])] = today
        self._save_feed_store()

    def _feed_entry(self, chat_id: int, msg_id: int) -> dict | None:
        return self._feed_store().get(str(chat_id), {}).get(str(msg_id))

    def _feed_session(self, chat_id: int, msg_id: int) -> str | None:
        """Session for replies to a feed message: its own, made on first use."""
        if not self.multi_session:
            return None
        entry = self._feed_entry(chat_id, msg_id)
        if entry.get("session") not in self._get_chat_data(chat_id)["sessions"]:
            entry["session"] = self.create_new_session(chat_id, activate=False)
            self._save_feed_store()
        return entry["session"]

    def _feed_prompt(self, chat_id: int, msg_id: int, session_key: str | None, text: str) -> str:
        """Prefix the item's content the first time its session hears about it."""
        entry = self._feed_entry(chat_id, msg_id)
        if self.multi_session:
            fresh = not self.get_session_uuid(chat_id, session_key)
        else:
            fresh = not entry.get("opened")
            entry["opened"] = True
            self._save_feed_store()
        if not fresh:
            return text
        source = f" from {entry['feed']}" if entry.get("feed") else ""
        return (
            f"I'm replying to this item{source}, which you posted to me in Telegram:\n\n"
            f"{entry['text']}\n\n---\n\n{text}"
        )

    async def _send_feed_html(
        self, chat_id: int, html: str, notify: bool, preview_url: str = "", markup=None
    ) -> Message:
        """Send one feed message, waiting out Telegram's flood limit if hit."""
        preview = (
            LinkPreviewOptions(url=preview_url) if preview_url else LinkPreviewOptions(is_disabled=True)
        )
        for _ in range(3):
            try:
                return await _retry_on_network_error(
                    lambda: self._app.bot.send_message(
                        chat_id, html, parse_mode="HTML", link_preview_options=preview,
                        disable_notification=not notify, reply_markup=markup,
                    )
                )
            except RetryAfter as e:
                wait = e.retry_after.total_seconds() if isinstance(e.retry_after, dt.timedelta) else e.retry_after
                self._log.warning(f"Feed: flood limit, waiting {wait}s")
                await asyncio.sleep(wait + 1)
            except BadRequest as e:
                self._log.warning(f"Feed: HTML rejected ({e}), sending as plain text")
                plain = re.sub(r"<[^>]+>", "", html)
                return await _retry_on_network_error(
                    lambda: self._app.bot.send_message(
                        chat_id, html_mod.unescape(plain), link_preview_options=preview,
                        disable_notification=not notify, reply_markup=markup,
                    )
                )
        raise RuntimeError("Feed: still flood-limited after 3 waits")

    async def _post_feed(self, path: Path) -> None:
        """Post a claimed outbox file: header, then one message per item, then the rest."""
        async with self._feed_lock:
            try:
                payload = json.loads(path.read_text())
                feed = tgjobs.validate_feed(payload["feed"])
                chat_id = payload.get("chat_id") or self.default_chat_id
                if not chat_id:
                    raise ValueError("no chat_id and the bot has no authorized user")
            except Exception:
                self._log.exception(f"Feed {path.name}: unreadable, kept as .failed")
                path.rename(path.with_suffix(".failed"))
                return

            items, repeats = self._drop_recent_links(chat_id, feed["items"] + feed["more"])
            if repeats:
                self._log.info(f"Feed {path.name}: skipped {len(repeats)} link(s) sent in the last {FEED_DEDUP_DAYS} days")
            # Repeats free up places in the top items, so promote from "more".
            top = len(feed["items"])
            items, more = items[:min(top, FEED_MAX_ITEMS)], items[min(top, FEED_MAX_ITEMS):]
            title = feed["title"]
            self._log.info(f"Feed {path.name}: posting {len(items)} item(s) + {len(more)} more to chat {chat_id}")
            sent = 0
            try:
                if feed["header"]:
                    header = f"**{title}**\n\n{feed['header']}" if title else feed["header"]
                    for chunk in _split_text(header):
                        msg = await self._send_feed_html(chat_id, markdown_to_telegram_html(chunk), notify=True)
                        self._remember_feed_message(chat_id, msg.message_id, title, feed["header"])
                        await asyncio.sleep(FEED_SEND_GAP)
                for item in items:
                    html, plain = render_feed_item(item)
                    url = item.get("url", "")
                    markup = None
                    if url:
                        markup = InlineKeyboardMarkup(
                            [[InlineKeyboardButton(FEED_SUMMARIZE_LABEL, callback_data="feed:sum")]]
                        )
                    msg = await self._send_feed_html(
                        chat_id, html, notify=not feed["header"] and sent == 0, preview_url=url, markup=markup,
                    )
                    self._remember_feed_message(chat_id, msg.message_id, title, plain, url)
                    self._mark_links_sent(chat_id, [item])
                    sent += 1
                    await asyncio.sleep(FEED_SEND_GAP)
                if more:
                    chunks, plain = render_feed_more(more, title)
                    for chunk in chunks:
                        msg = await self._send_feed_html(chat_id, chunk, notify=False)
                        self._remember_feed_message(chat_id, msg.message_id, title, plain)
                        await asyncio.sleep(FEED_SEND_GAP)
                    self._mark_links_sent(chat_id, more)
            except Exception:
                self._log.exception(f"Feed {path.name}: failed after {sent} item(s), kept as .failed")
                path.rename(path.with_suffix(".failed"))
                return
            path.unlink()
            self._log.info(f"Feed {path.name}: done")

    async def _run_job(self, job: dict) -> None:
        """Send a job's prompt to Claude and post the reply, unless it is silent."""
        job_id, chat_id, prompt = job["id"], job["chat_id"], job["prompt"]
        if job_id in self._running_jobs:
            self._log.info(f"Job {job_id} ({prompt!r}) still running, skipping this run")
            return
        self._running_jobs.add(job_id)
        try:
            session_key = None
            if self.multi_session:
                data = self._get_chat_data(chat_id)
                session_key = job.get("session")
                if session_key == "new":
                    session_key = self.create_new_session(chat_id, activate=False)
                elif session_key not in data["sessions"]:
                    session_key = data["active"]
            held = (chat_id, session_key or "_")
            self._log.info(f"Job {job_id}: running {prompt!r} in session {session_key or 'main'}")
            async with self.get_session_lock(chat_id, session_key):
                self._job_held.add(held)
                try:
                    result, _ = await self.call_claude_with_retry(prompt, chat_id, session_key, chat=None)
                finally:
                    self._job_held.discard(held)
            if result.strip().strip("`").lower().startswith(tgjobs.SILENT_MARK):
                self._log.info(f"Job {job_id}: silent")
                return
            if result.startswith(("Claude error", "Claude timed out", "Claude returned an empty")):
                result = f"Scheduled job `{prompt}` failed.\n{result}"
            await self._deliver(chat_id, result, session_key, buttons=job.get("buttons"))
        except Exception:
            self._log.exception(f"Job {job_id} ({prompt!r}) failed")
        finally:
            self._running_jobs.discard(job_id)

    def _render_jobs(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
        """Text and buttons for the /jobs control panel."""
        jobs = self.jobs.list(chat_id)
        if not jobs:
            return "No scheduled jobs.", None
        lines, rows = ["<b>Scheduled jobs</b>"], []
        for n, job in enumerate(jobs, 1):
            if job["paused"]:
                state = "⏸ paused"
            else:
                state = "next " + dt.datetime.fromisoformat(job["next_run"]).strftime("%H:%M")
            lines.append(
                f"{n}. <code>{html_mod.escape(job['prompt'])}</code>\n"
                f"    {tgjobs.describe_schedule(job)} · {state}"
            )
            toggle = ("▶️ Resume", "resume") if job["paused"] else ("⏸ Pause", "pause")
            rows.append([
                InlineKeyboardButton(f"{toggle[0]} {n}", callback_data=f"job:{toggle[1]}:{job['id']}"),
                InlineKeyboardButton(f"⚡ Run {n}", callback_data=f"job:run:{job['id']}"),
                InlineKeyboardButton(f"🗑 Delete {n}", callback_data=f"job:del:{job['id']}"),
            ])
        if all(j["paused"] for j in jobs):
            bulk = InlineKeyboardButton("▶️ Resume all", callback_data="job:resumeall:")
        else:
            bulk = InlineKeyboardButton("⏸ Pause all", callback_data="job:pauseall:")
        rows.append([bulk, InlineKeyboardButton("🛑 Stop all", callback_data="job:delall:")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    # --- Slash command discovery ---

    def discover_claude_commands(self) -> list[tuple[str, str]]:
        """Scan .claude/commands/ and .claude/skills/ for available slash commands."""
        search_dirs = []
        for base in [Path(self.working_dir), Path.home()]:
            search_dirs.append(base / ".claude" / "commands")
            search_dirs.append(base / ".claude" / "skills")

        commands: list[tuple[str, str]] = []
        seen: set[str] = set()

        for d in search_dirs:
            if not d.is_dir():
                continue
            for f in sorted(d.iterdir()):
                # Commands are .md files; skills are directories with SKILL.md
                if f.is_file() and f.suffix == ".md":
                    name = f.stem
                    desc_file = f
                elif f.is_dir() and (f / "SKILL.md").is_file():
                    name = f.name
                    desc_file = f / "SKILL.md"
                else:
                    continue
                if name in seen:
                    continue
                seen.add(name)
                try:
                    with desc_file.open() as fh:
                        first_line = fh.readline().strip()
                    desc = first_line.lstrip("#").strip() or name
                except OSError:
                    desc = name
                cmd_name = name.lower().replace(" ", "_").replace("-", "_")[:32]
                self._telegram_to_claude_cmd[cmd_name] = name
                commands.append((cmd_name, desc[:256]))

        return commands

    # --- Handler factories ---

    def _authorized(self, func):
        """Decorator that checks if user is in this bot's authorized list."""
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            user_id = update.effective_user.id
            if user_id not in self.authorized_user_ids:
                self._log.warning(f"Unauthorized access attempt from user {user_id}")
                if update.callback_query:
                    await update.callback_query.answer("Unauthorized.")
                elif update.effective_message:
                    await update.effective_message.reply_text("Unauthorized.")
                return
            try:
                return await func(update, context)
            except TimedOut:
                # Reply timed out but the action likely completed — don't
                # bother the user with a scary error for a cosmetic timeout.
                self._log.warning(f"Handler {func.__name__} hit a timeout (non-critical)")
        return wrapper

    def _make_handlers(self):
        """Create handler functions closed over this BotInstance."""
        bot = self

        @bot._authorized
        async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id
            user_text = update.message.text
            if not user_text:
                return

            await bot._run_with_lock(update, chat_id, user_text)

        @bot._authorized
        async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id
            doc = update.message.document

            file_name = doc.file_name or f"document_{doc.file_id}"
            save_path = bot.downloads_dir / file_name
            if not await _download_to_disk(doc, save_path, update, "document"):
                return
            bot._log.info(f"Downloaded document: {save_path}")

            caption = update.message.caption or ""
            prompt = f"I'm sending you a file saved at: {save_path}\nFilename: {file_name}"
            if caption:
                prompt += f"\n\nUser message: {caption}"
            else:
                prompt += "\n\nPlease read and summarize this file."

            await bot._run_with_lock(update, chat_id, prompt)

        @bot._authorized
        async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id

            photo = update.message.photo[-1]
            file_name = f"photo_{photo.file_unique_id}.jpg"
            save_path = bot.downloads_dir / file_name
            if not await _download_to_disk(photo, save_path, update, "photo"):
                return
            bot._log.info(f"Downloaded photo: {save_path}")

            caption = update.message.caption or ""
            prompt = f"I'm sending you an image saved at: {save_path}"
            if caption:
                prompt += f"\n\nUser message: {caption}"
            else:
                prompt += "\n\nPlease describe and analyze this image."

            await bot._run_with_lock(update, chat_id, prompt)

        @bot._authorized
        async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id
            if bot.multi_session:
                key = bot.create_new_session(chat_id)
                await update.message.reply_text(
                    f"New session {key} created and set as active. "
                    "Old sessions are kept — reply to a previous bot message to resume one."
                )
            else:
                bot.clear_session(chat_id)
                await update.message.reply_text(
                    "Session cleared. Next message starts a fresh conversation."
                )

        @bot._authorized
        async def cmd_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id
            if bot.multi_session:
                data = bot._get_chat_data(chat_id)
                lines = []
                for key, uuid in data["sessions"].items():
                    marker = " ← active" if key == data["active"] else ""
                    status = "started" if uuid else "not started"
                    lines.append(f"  {key}{marker}: {status}")
                msg = "Sessions:\n" + "\n".join(lines) if lines else "No sessions yet."
                await update.message.reply_text(msg)
            else:
                session_id = bot.get_session_id(chat_id)
                if session_id:
                    await update.message.reply_text(f"Session: {session_id}")
                else:
                    await update.message.reply_text("No active session.")

        @bot._authorized
        async def handle_claude_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            chat_id = update.effective_chat.id
            user_text = update.message.text

            parts = user_text.split(None, 1)
            tg_cmd = parts[0].lstrip("/").split("@")[0]
            original = bot._telegram_to_claude_cmd.get(tg_cmd, tg_cmd)
            user_text = "/" + original
            if len(parts) > 1:
                user_text += " " + parts[1]

            await bot._run_with_lock(update, chat_id, user_text)

        @bot._authorized
        async def cmd_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            text, markup = bot._render_jobs(update.effective_chat.id)
            await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)

        @bot._authorized
        async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            query = update.callback_query
            chat_id = update.effective_chat.id
            kind, _, rest = (query.data or "").partition(":")

            if kind == "job":
                action, _, job_id = rest.partition(":")
                note = ""
                if action == "pause":
                    bot.jobs.set_paused(chat_id, True, [job_id])
                elif action == "resume":
                    bot.jobs.set_paused(chat_id, False, [job_id])
                elif action == "del":
                    bot.jobs.remove(chat_id, ids=[job_id])
                elif action == "pauseall":
                    bot.jobs.set_paused(chat_id, True)
                elif action == "resumeall":
                    bot.jobs.set_paused(chat_id, False)
                elif action == "delall":
                    note = f"Stopped {len(bot.jobs.remove(chat_id, everything=True))} job(s)."
                elif action == "run":
                    job = bot.jobs.take(chat_id, job_id)
                    if job:
                        bot._spawn(bot._run_job(job))
                        note = "Running now."
                    else:
                        note = "That job no longer exists."
                await query.answer(note)
                text, markup = bot._render_jobs(chat_id)
                try:
                    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
                except BadRequest:
                    pass  # panel unchanged

            elif kind == "say":
                # Quick-reply button (job or question): send its label to
                # that message's session, as if the user had typed it.
                label = next(
                    (b.text for row in (query.message.reply_markup.inline_keyboard if query.message.reply_markup else [])
                     for b in row if b.callback_data == query.data),
                    None,
                )
                if not label:
                    await query.answer("This button has expired.")
                    return
                msg_id = query.message.message_id
                session_key = bot.session_for_bot_message(chat_id, msg_id) if bot.multi_session else None
                lock = bot.get_session_lock(chat_id, session_key)
                if lock.locked() and (chat_id, session_key or "_") not in bot._job_held:
                    await query.answer("Still processing the previous message. Try again in a moment.")
                    return
                await query.answer(label)
                try:
                    await query.edit_message_reply_markup(None)
                except BadRequest:
                    pass
                async with lock:
                    await bot._invoke_claude(query.message.chat, chat_id, label, session_key, quote_id=msg_id)

            elif kind == "feed":
                # "Read & summarize" under a feed item: ask in that item's session.
                msg_id = query.message.message_id
                entry = bot._feed_entry(chat_id, msg_id)
                if not entry or not entry.get("url"):
                    await query.answer("This item has expired.")
                    return
                session_key = bot._feed_session(chat_id, msg_id)
                lock = bot.get_session_lock(chat_id, session_key)
                if lock.locked() and (chat_id, session_key or "_") not in bot._job_held:
                    await query.answer("Still working on this item. Try again in a moment.")
                    return
                await query.answer("Reading…")
                try:
                    await query.edit_message_reply_markup(None)
                except BadRequest:
                    pass
                async with lock:
                    prompt = FEED_SUMMARIZE_PROMPT.format(url=entry["url"])
                    prompt = bot._feed_prompt(chat_id, msg_id, session_key, prompt)
                    await bot._invoke_claude(query.message.chat, chat_id, prompt, session_key, quote_id=msg_id)

            else:
                await query.answer()

        @bot._authorized
        async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if bot.multi_session:
                await update.message.reply_text(
                    "Claude Code bot ready.\n\n"
                    "Send any message to chat with Claude.\n"
                    "/new - Create a new session (old sessions are kept)\n"
                    "/session - List all sessions\n"
                    "/jobs - List and control scheduled jobs\n\n"
                    "Reply to a bot message to continue that session thread."
                )
            else:
                await update.message.reply_text(
                    "Claude Code bot ready.\n\n"
                    "Send any message to chat with Claude.\n"
                    "/new - Start a fresh session\n"
                    "/session - Show current session ID\n"
                    "/jobs - List and control scheduled jobs"
                )

        return {
            "handle_message": handle_message,
            "handle_document": handle_document,
            "handle_photo": handle_photo,
            "cmd_new": cmd_new,
            "cmd_session": cmd_session,
            "handle_claude_command": handle_claude_command,
            "cmd_start": cmd_start,
            "cmd_jobs": cmd_jobs,
            "handle_callback": handle_callback,
        }

    # --- Lifecycle ---

    async def build_and_start(self) -> None:
        """Build the Application, register handlers, and start polling."""
        # Concurrent updates: /jobs, buttons and other sessions stay responsive
        # while Claude works. Per-session locks serialize the Claude calls.
        app = Application.builder().token(self.token).concurrent_updates(True).build()

        handlers = self._make_handlers()

        app.add_handler(CommandHandler("start", handlers["cmd_start"]))
        app.add_handler(CommandHandler("new", handlers["cmd_new"]))
        app.add_handler(CommandHandler("session", handlers["cmd_session"]))
        app.add_handler(CommandHandler("jobs", handlers["cmd_jobs"]))
        app.add_handler(CallbackQueryHandler(handlers["handle_callback"]))
        app.add_handler(MessageHandler(filters.COMMAND, handlers["handle_claude_command"]))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers["handle_message"]))
        app.add_handler(MessageHandler(filters.Document.ALL, handlers["handle_document"]))
        app.add_handler(MessageHandler(filters.PHOTO, handlers["handle_photo"]))

        async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
            err = context.error
            self._log.error(f"Update caused error: {err}", exc_info=err)
            if not (isinstance(update, Update) and update.effective_message):
                return
            if isinstance(err, NetworkError):
                # Use the error message if we set a specific one, otherwise generic
                err_msg = str(err)
                if err_msg and "Please resend" in err_msg:
                    msg = err_msg
                else:
                    msg = "Network error while processing your message. Please try again."
            else:
                err_name = type(err).__name__
                msg = f"Something went wrong ({err_name}). Please try again."
            try:
                await update.effective_message.reply_text(msg)
            except Exception:
                pass  # if we can't even send the error message, just log

        app.add_error_handler(error_handler)

        self._app = app

        await app.initialize()

        # Discover commands and register with Telegram (post_init doesn't
        # fire with manual lifecycle, so we do it here after initialize).
        claude_cmds = self.discover_claude_commands()
        all_commands = BOT_COMMANDS + claude_cmds
        self._log.info(
            f"Registering {len(all_commands)} commands "
            f"({len(BOT_COMMANDS)} bot + {len(claude_cmds)} Claude)"
        )
        # set_my_commands is non-essential; don't let a timeout block startup
        try:
            await app.bot.set_my_commands(all_commands)
        except NetworkError:
            self._log.warning("Failed to register commands (network), will retry later")
            asyncio.create_task(self._retry_set_commands(all_commands))

        for path in self.outbox.stale() if self.outbox.dir.is_dir() else []:
            # Claimed by a run that stopped mid-post; reposting would duplicate.
            self._log.warning(f"Feed {path.name}: interrupted by a restart, kept as .failed")
            path.rename(path.with_suffix(".failed"))

        await app.updater.start_polling(drop_pending_updates=True)
        await app.start()
        self._sched_task = asyncio.create_task(self._scheduler_loop())

        self._log.info(
            f"Bot '{self.name}' started (authorized users: {self.authorized_user_ids})"
        )

    async def _retry_set_commands(self, commands: list[tuple[str, str]]) -> None:
        """Retry registering commands in the background."""
        for delay in [10, 30, 60]:
            await asyncio.sleep(delay)
            try:
                await self._app.bot.set_my_commands(commands)
                self._log.info("Successfully registered commands on retry")
                return
            except Exception:
                self._log.warning(f"Retry set_my_commands failed, next in {delay}s")

    async def stop(self) -> None:
        """Gracefully shut down the bot."""
        if self._app:
            self._log.info(f"Stopping bot '{self.name}'...")
            if self._sched_task:
                self._sched_task.cancel()
            await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()
            self._log.info(f"Bot '{self.name}' stopped.")


# --- Configuration ---

CONFIG_FILE = Path(__file__).parent / "bots_config.yaml"


def load_config() -> list[BotInstance]:
    """Load bot configuration from bots_config.yaml."""
    if not CONFIG_FILE.exists():
        logger.error(f"Config file not found: {CONFIG_FILE}")
        logger.error("Please create bots_config.yaml (see bots_config.sample.yaml)")
        sys.exit(1)

    with open(CONFIG_FILE) as f:
        config = yaml.safe_load(f)

    # Top-level defaults
    default_claude_bin = config.get("claude_bin", "claude")
    default_claude_timeout = config.get("claude_timeout", 300)

    bots_cfg = config.get("bots", [])
    if not bots_cfg:
        logger.error("No bots configured in bots_config.yaml")
        sys.exit(1)

    instances = []
    for bot_cfg in bots_cfg:
        name = bot_cfg["name"]

        token = bot_cfg.get("token")
        if not token:
            logger.error(f"Bot '{name}': no token configured")
            sys.exit(1)

        working_dir = bot_cfg.get("working_dir", ".")
        authorized_list = list(bot_cfg.get("authorized_user_ids", []))
        authorized = set(authorized_list)

        claude_timeout = bot_cfg.get("claude_timeout", default_claude_timeout)
        allowed_tools = bot_cfg.get("allowed_tools", BotInstance.DEFAULT_ALLOWED_TOOLS)
        verbose = bot_cfg.get("verbose", True)
        multi_session = bot_cfg.get("multi_session", False)
        daily_session = bot_cfg.get("daily_session", False)

        instances.append(BotInstance(
            name=name,
            token=token,
            authorized_user_ids=authorized,
            working_dir=working_dir,
            claude_bin=default_claude_bin,
            claude_timeout=claude_timeout,
            allowed_tools=allowed_tools,
            verbose=verbose,
            multi_session=multi_session,
            daily_session=daily_session,
            default_chat_id=bot_cfg.get("feed_chat_id") or (authorized_list[0] if authorized_list else None),
        ))

    return instances


# --- Main ---

async def _retry_bot_start(inst: BotInstance, delays=(15, 30, 60, 120)) -> None:
    """Retry starting a bot that failed on initial startup."""
    for delay in delays:
        logger.info(f"Retrying bot '{inst.name}' in {delay}s...")
        await asyncio.sleep(delay)
        try:
            await inst.build_and_start()
            logger.info(f"Bot '{inst.name}' started on retry")
            return
        except Exception:
            logger.warning(f"Retry for bot '{inst.name}' failed", exc_info=True)
    logger.error(f"Bot '{inst.name}' failed all retry attempts")


async def run_all() -> None:
    """Start all configured bots and wait for shutdown signal."""
    instances = load_config()

    # Start all bots, tolerating individual failures
    started = 0
    for inst in instances:
        try:
            await inst.build_and_start()
            started += 1
        except Exception:
            logger.error(f"Failed to start bot '{inst.name}', will retry in background", exc_info=True)
            asyncio.create_task(_retry_bot_start(inst))

    if started == 0:
        logger.error("No bots started successfully, exiting")
        sys.exit(1)

    logger.info(f"{started}/{len(instances)} bot(s) running. Press Ctrl+C to stop.")

    # Wait for shutdown signal
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()

    # Graceful shutdown
    logger.info("Shutting down...")
    for inst in instances:
        await inst.stop()
    logger.info("All bots stopped.")


def main() -> None:
    asyncio.run(run_all())


if __name__ == "__main__":
    main()
