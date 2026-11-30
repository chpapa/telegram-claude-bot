# Telegram Claude Code Bot

Telegram bot that forwards messages to Claude Code CLI. Supports text, documents (PDF), and photos. Multiple bot instances can run in a single process, each with its own token, authorized users, and working directory.

## Project Structure

| File | Purpose |
|------|---------|
| `telegram_claude_bot.py` | Main bot script |
| `bots_config.yaml` | Multi-bot configuration (not in git) |
| `bots_config.sample.yaml` | Sample config with all options documented |
| `tgjobs.py` | Scheduled-job store and the CLI Claude calls to schedule prompts (stdlib only, Python 3.9+) |
| `sessions_{name}.json` | Per-bot chat-to-session mapping (not in git) |
| `jobs_{name}.json` | Per-bot scheduled jobs (not in git) |
| `downloads_{name}/` | Per-bot downloaded files from Telegram (not in git) |

## Configuration

Copy `bots_config.sample.yaml` to `bots_config.yaml` and edit. See the sample for all available options with comments.

### Config fields

- `claude_bin`, `claude_timeout`: top-level defaults; per-bot values override.
- `token`: Telegram bot token (required per bot)
- `working_dir`: Claude's working directory (defaults to `.`)
- `name`: used for log prefixes, session files (`sessions_{name}.json`), and download dirs (`downloads_{name}/`)

## Scheduled Jobs

Each message runs a one-shot `claude --print`, so Claude's own session cron cannot work. The bot is the scheduler instead.

- Every Claude call gets `TGBOT_NAME`, `TGBOT_CHAT_ID`, `TGBOT_SESSION` and `TGJOBS` (path to `tgjobs.py`) in its environment. A skill detects Telegram by `TGBOT_NAME`.
- Claude schedules with `"$TGJOBS" add --prompt P (--minutes 1,31 | --at HH:MM | --now) [--session KEY|new] [--button LABEL]`, and `list`, `rm`, `pause`, `resume`. See the docstring in `tgjobs.py`.
- A due job's prompt goes to Claude as if the user typed it; the reply is posted to the chat with no typing or tool-status noise. A reply that starts with `[silent]` is not sent.
- `--session new` runs the job in a fresh session that is not made active. Its reply starts a thread: the user replies to it to continue (needs `multi_session`).
- `--button` labels appear under the reply; a tap sends the label to that session as a user message.
- Jobs expire at 04:00 by default. Missed recurring runs collapse into one; a one-shot more than 15 min late is dropped. A job waits for its session lock, and a user message queues behind a running job.
- `/jobs` (handled by the bot, no Claude call) lists the chat's jobs with Pause / Resume / Run / Delete buttons.
- `daily_session: true` (with `multi_session`) starts a fresh active session on the first plain message after 04:00.

## Service Management

The bot runs as a systemd user service.

```bash
# Check status
systemctl --user status telegram-claude-bot.service

# View logs (follow mode)
journalctl --user -u telegram-claude-bot.service -f

# Restart after code changes
systemctl --user restart telegram-claude-bot.service

# Stop
systemctl --user stop telegram-claude-bot.service

# Start
systemctl --user start telegram-claude-bot.service
```

The service unit file is at `~/.config/systemd/user/telegram-claude-bot.service`. If you change it, run `systemctl --user daemon-reload` before restarting.

## Live Debug Workflow

1. Stop the service: `systemctl --user stop telegram-claude-bot.service`
2. Run manually to see live output: `uv run python telegram_claude_bot.py`
3. Send test messages on Telegram, observe logs in terminal
4. When done, restart the service: `systemctl --user start telegram-claude-bot.service`

## Key Design Decisions

- Multi-bot: each bot is a `BotInstance` with independent state (sessions, locks, downloads)
- Long-polling (no webhooks, no public IP needed)
- `claude --print --output-format stream-json --resume SESSION_ID` for session continuity
- Per-session asyncio lock prevents concurrent Claude calls; updates are handled concurrently so `/jobs` and other sessions stay responsive
- Authorization by Telegram user ID (per-bot in `bots_config.yaml`)
- `--allowedTools Bash,Read,Write,Edit,Glob,Grep,WebFetch,WebSearch,Skill,Task`
- Working directory is per-bot, configured in `bots_config.yaml`

## Dependencies

Managed with `uv`. To add a package: `uv add <package>`
