# backlog-board

**Keep epics, tasks and decisions as plain Markdown that Claude Code reads and writes
across sessions, with a live read-only board to see where everything stands.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![CI](https://github.com/JakubProgrammingWorkspace/backlog-board/actions/workflows/ci.yml/badge.svg)](https://github.com/JakubProgrammingWorkspace/backlog-board/actions/workflows/ci.yml)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-d97757.svg)](https://docs.claude.com/en/docs/claude-code/plugins)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](#design-notes)
[![No build step](https://img.shields.io/badge/build%20step-none-brightgreen.svg)](#design-notes)

No MCP server, no database, no frontend build step. Just a Claude Code skill, one
stdlib-only Python script (`build.py`, copied into each project), and a small
stdlib-only Python HTTP server that ships with the plugin for the board itself.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/board-dark.png">
  <img alt="The backlog board showing a demo project, light theme (a dark version is shown in dark mode)" src="docs/screenshots/board.png">
</picture>

*The board for the demo backlog in [`examples/demo-project`](examples/demo-project), in the light theme, with a dark version ([`board-dark.png`](docs/screenshots/board-dark.png)) shown automatically when your GitHub theme is dark. The board itself has a theme toggle.*

## Quick start

```bash
/plugin marketplace add JakubProgrammingWorkspace/backlog-board
/plugin install backlog-board@backlog-board
```

Then, in your project, tell Claude: *"set up a backlog here and add an epic with tasks
for <your goal>"*. It creates `backlog/`, the epic and the task files, and runs
`build.py`. Open the board with `/backlog-board:backlog-board` (prints a
`http://127.0.0.1:3201/` URL). To see a populated board first, run the same command from
`examples/demo-project/`.

## Table of contents

- [Quick start](#quick-start)
- [Example workflow](#example-workflow)
- [Why](#why)
- [Install](#install)
- [Backlog format](#backlog-format)
- [The board](#the-board)
- [Working in a team](#working-in-a-team)
- [Updating](#updating)
- [Session boundaries](#session-boundaries)
- [Configuration reference](#configuration-reference)
- [Waiting on you: `needs:` and `decisions:`](#waiting-on-you-needs-and-decisions)
- [Regenerating INDEX.md](#regenerating-indexmd)
- [Requirements](#requirements)
- [Design notes](#design-notes)
- [Contributing](#contributing)
- [License](#license)

## Why

Agent-driven projects accumulate task state in ad-hoc places: a stale `plan.md`, a
giant hand-maintained "open issues" doc, a wishlist-flavoured `ADR.md` that never
records real decisions. This gives the agent (and you) one shared, git-committed
backlog instead: epics and tasks as markdown files with a small frontmatter contract,
a generated index the agent reads instead of scanning the directory, and a live
board for a human glance.

Deliberately not an MCP server — MCP tool schemas cost context on every turn whether
used or not. This is a skill: zero cost until triggered. The board server is a plain
local HTTP server started by the `SessionStart` hook or on request
(`/backlog-board:backlog-board`), not an always-on daemon, and it never accepts writes — tasks stay something Claude (or you) edit as files, never
something a UI mutates.

## Example workflow

How a piece of work flows across sessions. There is no dependency field: an
unfinished prerequisite is expressed with the `investigate` status plus a note naming it
(the status is defined as "something concrete and external is stopping otherwise-understood
work, e.g. another task"). The full backlog is in [`examples/demo-project`](examples/demo-project).

1. **Create the epic and tasks.** You ask Claude for a plan; it writes
   `backlog/epics/E-001-habit-tracker-cli.md` and one file per task, then runs
   `build.py`, which regenerates `INDEX.md`. A task looks like:

   ```markdown
   ---
   id: T-002
   title: Implement `habit add` and `habit done`
   epic: E-001
   status: investigate     # waiting on T-001
   priority: P1
   ---
   ## Context
   Blocked by T-001: the commands need `load()` / `save()`.
   ## Subtasks
   - [ ] `habit add <name>` creates a habit
   ```

2. **A session picks work.** Claude reads `INDEX.md`, takes a `todo` task, sets it
   claims it (`build.py --claim`), sets it `doing`, and works through the `## Subtasks`.
3. **It finishes.** Claude sets `review` (never `done` — that is the human's word),
   runs `build.py`, and offers a fresh session with a paste-ready `work T-0xx` line.
4. **You accept.** You set `status: done` and `completed:`, or leave it: after
   `review_after_days` of silence the board server promotes it to `done` itself.
5. **The blocker clears.** The next session moves T-002 from `investigate` to `todo`
   and picks it up. If a session stops mid-task, `/backlog-board:backlog-handoff` writes a
   continuation task so the next one starts cold with everything it needs.
6. **Housekeeping.** `done` items are deleted after `archive_after_days` (default 7
   working days) and the deletion is committed; git history keeps them.

## Install

```bash
/plugin marketplace add JakubProgrammingWorkspace/backlog-board
# or, from a local clone:
/plugin marketplace add ~/workspace/backlog-board
/plugin install backlog-board@backlog-board
```

Then, in each project you want it in, ask the agent to set up the backlog (or follow
`skills/backlog/reference/init.md` yourself):

```bash
mkdir -p backlog/epics backlog/tasks
cp "$CLAUDE_PLUGIN_ROOT/skills/backlog/build.py" backlog/build.py
python3 backlog/build.py
```

## Backlog format

```
backlog/
  INDEX.md            # generated — one row per task, in creation order — gitignored, rebuilt at session start
  build.py            # copied in at init and re-synced from the plugin on every session start, stdlib only — gitignored, not committed
  ADR.md              # append-only decision log — committed
  board.config.json   # optional, see Configuration reference — gitignored
  .gitignore          # generated — enforces "only .md files committed" below
  .board              # gitignored — written by the running board server (pid, port)
  .board-sessions     # gitignored — pids of the Claude sessions with this project open
                      # (live task claims are not here — they live in the git common dir)
  .board-nudge        # gitignored — last context-token count the context-nudge hook fired at
  epics/E-001-slug.md
  tasks/T-014-slug.md
```

**Only hand-written `.md` files under `backlog/` are ever committed** (`INDEX.md` is generated, so it is ignored too) — everything else above is
excluded via `backlog/.gitignore`, generated automatically (both `build.py` and the
board server write/verify it on every run — no install step, nothing to remember, and
hand-editing it is pointless since it's overwritten back to the canonical content on
the next run). `build.py` itself is gitignored too, deliberately: the plugin is its one
canonical source, so a project doesn't carry a copy that can silently drift out of sync;
a fresh clone or CI machine without the plugin needs it re-copied (install the plugin,
rerun the `cp` from `reference/init.md`).

See `skills/backlog/reference/templates.md` for the exact frontmatter and body shape of
epics, tasks, and ADR entries. Task status is one of:

| Status | Meaning |
|---|---|
| `investigate` | Not yet actionable — scope depends on a decision, an investigation, a websearch, or something concrete and external is stopping otherwise-understood work (another task, a missing credential, a vendor fix). |
| `todo` | Understood and ready to pick up, just not started. `inprogress` is accepted as an alias and treated exactly like `todo`. |
| `doing` | Actively being worked. The session claims the task first (`build.py --claim`), so a parallel session can't take it. |
| `review` | The agent believes the work is finished; awaiting human acceptance. Auto-promotes to `done` after an idle window unless a human accepts (or rejects) it first. |
| `done` | A human has looked at the work and accepted it. |

### IDs

New tasks and epics get short random IDs (`T-k7f2m`, `E-q4x9b`) from
`python3 backlog/build.py --new task|epic`, which Claude runs instead of picking a number.
There is no shared counter, so several people or branches can add tasks at the same time
without colliding; `build.py` still fails loudly on the rare duplicate. Order comes from
the `created:` timestamp (ISO date or datetime), not the ID. Existing numeric IDs
(`T-014`) stay valid and are never renamed.

### Renaming the data directory

If `backlog/` already means something else in a project (a queue, a metric, domain
data unrelated to this tracker), rename the data dir: put `{"dir": "your-name"}` in a
`.backlogrc.json` at the project root, before running `mkdir`. That file's name is
never itself configurable — it's the one fixed, predictable place `serve.py` checks to
find the (possibly renamed) data dir when walking up from an arbitrary cwd. `build.py`
doesn't need it: it's copied inside the data dir at init, so it always just operates on
its own containing folder regardless of what that's named. `.backlogrc.json` is
gitignored too (same policy) — the same generation mechanism appends one line for it to
the project's own root `.gitignore`, leaving everything else already in that file
untouched.

```json
{ "dir": "dev-tracker" }
```

`--dir NAME` on `serve.py` overrides it for a single invocation, same precedence shape
as the port option below (flag > config file > default).

## The board

```
/backlog-board:backlog-board
```

Starts (or reuses, if already running for this project) the plugin's board server and
prints its URL. It's `server/serve.py` — one file, stdlib only,
`http.server.ThreadingHTTPServer` — serving a vanilla JS/HTML/CSS frontend
(`server/static/`) that talks to it over `fetch` + Server-Sent Events. No build step,
no `node_modules`.

- **Live** — a background thread polls `backlog/`'s file mtimes; any change pushes an
  SSE event, the open board refetches and re-renders in place (filters, scroll
  position, and any open task drawer preserved).
- **Search** — client-side, over id/title/task body, plus epic and priority filters —
  fine at the scale a single project's backlog reaches; would move server-side well
  past ~1000 tasks.
- **Read-only, deliberately** — no write endpoints at all. Moving a card, checking a
  subtask box, editing a title — none of that happens in the UI. Tasks stay something
  the agent (or you) edit as files; the board only reflects them.
- **Automatic review acceptance** — every real startup (not a reuse), and again once
  per calendar day the server stays running, promotes `review` tasks idle for
  `review_after_days` (default 1 working day, weekends excluded, measured from
  `updated:` — a human editing the review notes buys another day) to `done`, stamping
  `completed:` itself. Turn it off with `review_auto_accept: false` to make `review` a
  hard human-only gate instead.
- **Automatic retention** — the same schedule as the sweep above deletes `done`
  tasks and epics older than `archive_after_days` (default 7 working days, weekends
  excluded), measured from `completed:` (an epic falls back to the latest `completed:`
  among its own tasks) and commits the deletion as `Backlog tasks update <date>`. A file is only deleted if it is tracked and
  clean, so it is always recoverable (`git log --diff-filter=D -- backlog/tasks/T-051-*`,
  then `git show <sha>^:<path>`). IDs are random (`T-k7f2m`), so a deleted ID is practically never issued again. Manual `build.py --archive` does the same, immediately.
- **Starts and stops with Claude Code** — the plugin installs both hooks, so there's
  nothing to wire up per project and nothing to remember. `SessionStart` runs
  `serve.py` (which also re-syncs `backlog/build.py` from the plugin); `SessionEnd` runs `serve.py --session-end`, which stops the server
  **only when the session leaving was the last one**. One board server is shared
  across every Claude session and terminal tab open on the same project, so each
  start registers its `CLAUDE_PID` in `backlog/.board-sessions` and each exit removes
  it — closing session A while B is still open leaves the board up for B. A session
  killed outright (`kill -9`, no `SessionEnd`) leaves a stale pid, which the next
  start or exit prunes by liveness check. If that was the last session, the server
  notices by itself: it checks every 60 s and stops after two checks in a row find no
  live session (about two minutes). A server started by hand outside Claude registers
  no session and is never stopped this way. `/clear` fires `SessionEnd` too, and is deliberately exempt — it's
  immediately followed by a `SessionStart`, so stopping there would just flap the
  server. `serve.py --stop` remains the manual, unconditional "shut it down now" — it
  ignores the registry (and clears it), safe to run even if nothing is running.

If the port is already taken by something that isn't this project's own board server,
the launcher does **not** fall back to a random port — it prints a warning and exits
without starting anything. That warning surfaces through the `SessionStart` hook as a
normal Claude Code message, so you'll see it in-session rather than a server silently
coming up somewhere unexpected. Fix it by freeing the port, or pointing
`board.config.json`/`--port` at a different one.

## Working in a team

Set `{"team": true}` in `board.config.json`. Every board otherwise runs the review
auto-accept and the retention sweep on its own machine, so one person's board can
accept a task a teammate is still reviewing, and every machine commits its own
`Backlog tasks update` to main. `team` turns those off (set a key explicitly to turn
it back on).

- **IDs** are random, so people and branches can add tasks concurrently without clashing,
  and `INDEX.md` is gitignored, so it never conflicts.
- **The sweeps** never run mid rebase/merge/cherry-pick or on a detached `HEAD`.
  Retention (delete + commit) runs only on `main`/`master` by default
  (`auto_commit_branches`). Review auto-accept runs on any branch by default
  (`review_auto_accept_branches`); teams on `team: true` have it off anyway.
- **Convention:** flip `doing`/`review` on the feature branch, in the same commits as
  the code, so merging delivers both. Accept (`done`) on `main`.
- **Shared settings:** `board.config.json` is gitignored, so each person has their own.
  Commit it with `git add -f backlog/board.config.json` if the team should share it.
- A task's `status` lives in its file, so it is per branch; the board shows what is
  checked out. Live claims (below) are per clone, so they don't cross machines, and
  there is no assignee field. Locks, messages and the lead are per machine too; see
  "Teams: what it takes to share the bus" below.

### Several agents at once

Parallel Claude sessions in one project claim a task before starting it
(`build.py --claim T-x`). The claim lives in the git common dir, shared by every
worktree and never committed, so a second session can't take a task another live
session holds, and the board shows the branch on the card. If two sessions share one
working tree, the later one moves into a `task/<id>` worktree. Claims disappear when
the Claude process exits. A linked worktree reads the main worktree's
`board.config.json` and `.backlogrc.json`, so settings follow you into it.

**Agents talk to each other.** Sessions on one machine message each other with Claude
Code's own `ListAgents` and `SendMessage`, the same way a session talks to its
subagents. An idle session wakes up when a message arrives. To wait for a peer's heavy
job (docker tests, migration, long calculation) an agent sends `SendMessage` with
`notify_when_idle: true` and gets one notice when the peer finishes. It does not poll.
The plugin adds what Claude Code lacks:

- **Who works here.** Hooks keep `backlog-sessions.json` in the git common dir (live
  sessions, branch, path, start time). At session start, and before the first edit (or
  the first edit after a new session joins), the agent is told which other agents work
  in this repo and how to reach them. A session that shares its checkout with another is
  told to ask first or move into a `task/<id>` worktree. With no other session, nothing
  is printed. The before-edit check reads one small JSON file and starts nothing else.
- **A record.** Every `SendMessage` is logged to `backlog-bus.jsonl`, and the board's
  **Activity** tab shows sessions and the conversation. The branch is refreshed on every
  prompt, so the board shows the real one after a `git checkout -b`.
- **Evidence.** `build.py --overlap [files] [--db NAME]` checks other sessions, every git
  worktree, their uncommitted and committed files and database-touching files, and ends
  in `SAFE`, `WARN` (merge-conflict risk) or `RISK` (can break a running test or shared
  database).

The protocol (announce work, warn before a heavy job, say when it is done, wait with
`notify_when_idle`) is in the backlog skill. The **lead** is the oldest session active in
the last 30 minutes; it settles conflicts. Idle time comes from the modification time of
Claude's own session transcript (contents are never read or sent to the board).
Subagents belong to their parent session. The older file-based commands (`--say`,
`--inbox`, `--lock`/`--unlock`) still work but are deprecated. Three small pid
registries exist (`.board-sessions` for the server, claims, and the bus sessions file);
merging them is a possible later cleanup, deliberately not done because
`.board-sessions` decides when the server stops. Messages carry `user`/`origin`/`visibility`
fields, reserved so a chat bridge (Telegram, Discord, Signal) can later relay team traffic.

### Teams: what it takes to share the bus (not built yet)

The bus (messages, locks, lead) is **local to one machine**. Git shares only task files,
so teammates' sessions cannot see each other's locks, claims or messages. Making that
work needs a chat app as the transport; nothing below exists in the plugin yet, only
the message format is ready for it (`id` is globally unique, and `user`, `origin`,
`visibility` are reserved fields).

What has to be done:

1. **Choose the chat app and create a bot for it.**
   - Telegram: create a bot with BotFather, add it to the team group, note the chat id.
   - Discord: a webhook for outgoing messages, a bot token to read incoming ones.
   - Slack: an app with a bot token and one channel.
   - Google Chat: a webhook handles outgoing only. Reading incoming messages needs a
     Chat app with a public HTTPS endpoint (or Pub/Sub), so expect outgoing-only.
   - Signal: self-hosted `signal-cli`.
2. **Write the bridge** — a separate, optional process (stdlib `urllib`, no new
   dependency), one per machine, started like the board server. It
   - tails `backlog-bus.jsonl` and posts messages marked `visibility: "team"` to the channel;
   - polls the channel and appends incoming messages to the local bus with
     `origin: "<app>"`, `user: "<name>"` and the original message `id` (so repeats are dropped);
   - never forwards a message whose `origin` is not `local`, which prevents echo loops.
3. **Add the plugin pieces the bridge needs:**
   - `build.py --say ... --team`, because agents can only post local messages today;
   - a config list of kinds that are shared automatically (for example `warning`,
     `result`, `handoff`, `lock`, `unlock`);
   - a `user` and `origin` badge on the Activity tab, and a `bridge` block in
     `board.config.json`: `{"type": "telegram", "token": "...", "chat_id": "...", "user": "anna"}`.
4. **Show remote state as advice, not enforcement.** Remote locks and `intent` messages
   (with `--files`) are folded into `--overlap`, so an agent sees "anna's session holds
   `docker-tests`" or "anna is editing `src/db.py`". `--overlap` still cannot inspect a
   teammate's worktree, so it only knows what they posted.
5. **Decide the rules as a team.** One channel per repository, who may join it, and
   that branch names, file paths and note text leave the machine once a message is
   marked `team`. Everything else stays local.
6. **Keep secrets out of git.** The token lives in `backlog/board.config.json`, which is
   gitignored. Do not commit it, and do not put credentials or customer data into messages.

Until then, teams coordinate the old way: random IDs, per-branch `status`, and the
convention under "Working in a team".

## Updating

1. `/plugin marketplace update backlog-board`, then `/plugin update backlog-board`
   (or use the `/plugin` menu).
2. Restart the Claude Code session so the hooks and the board server load the new
   version. If the board still looks old, stop it with `serve.py --stop` and start it
   again.
3. `backlog/build.py` in each project is re-synced from the plugin on the next session
   start; there is nothing to copy by hand.
4. Installed from a local clone? Bump `version` in `.claude-plugin/plugin.json` first —
   Claude keeps using its cached copy until the version changes.
5. Upgrading from a version that committed `INDEX.md`? Run
   `git rm --cached backlog/INDEX.md` once and commit; it is gitignored from now on.

## Session boundaries

Long sessions cost more and think worse, so the skill's working rule is one task per
session — full detail in "Session boundaries" in `skills/backlog/SKILL.md`.

- **On `review`**, the agent asks whether to start a fresh session (prints a paste-ready
  `work T-0xx` line for you to run after `/clear`), delegate the next task to a
  subagent (whose entire prompt is that task's file — no context re-explained), or
  keep going. Nothing here starts or clears a session itself; only you can.
- **`/backlog-board:backlog-handoff`** — for stopping mid-task rather than finishing one: writes a
  self-contained continuation task (state reached, `path:line`s, verify command,
  what's left) and prints the resume line.
- **Wide investigations** — before a broad read-only dig (multi-file grep, "what
  touches X", a websearch) the agent offers to hand it to a subagent and folds the
  answer back into the task's `## Context`. It asks first, and only when the read is
  wide and the answer small — a subagent cold-starts uncached, so it buys main-context
  lifetime, not lower total spend.
- **A `UserPromptSubmit` hook** (`serve.py --context-nudge`) reads the real context
  size straight from the transcript's token usage — not an estimate — and, once past
  `nudge_at_tokens` with a `doing` task on the current session, injects a one-line
  reminder naming it. Re-fires every `nudge_every_tokens` past that; silent below
  threshold or with nothing `doing`, so it costs nothing most of the time. The
  threshold never applies to an `investigate` task — an open investigation is
  legitimately token-heavy and open-ended, and shouldn't get nagged to wrap up.

## Configuration reference

All keys are optional, live in `backlog/board.config.json`, and are gitignored (commit
it yourself if the team should share settings):

| Key | Default | Meaning |
|---|---|---|
| `port` | `3201` | Board server port. Precedence: `--port` flag > this file > default. |
| `host` | `"127.0.0.1"` | Address the server binds. `"0.0.0.0"` opens the board to the local network. The board has no auth, so anyone who can reach it can read it. Restart the server after a change. |
| `review_after_days` | `1` | Age in working days (from `updated:`, weekends excluded) after which a `review` task auto-promotes to `done`. |
| `team` | `false` | One switch for shared repos: makes `review_auto_accept`, `archive_enabled` and `auto_commit` default to `false`, so no teammate's board edits or commits task files on its own. Any of those keys set explicitly still wins. |
| `review_auto_accept` | `true` (`false` with `team`) | Turns the automatic review-acceptance sweep off — `review` becomes a hard human-only gate. |
| `auto_commit` | `true` (`false` with `team`) | After the sweep deletes items, commit just those deletions as `Backlog tasks update <YYYY-MM-DD>`. |
| `archive_after_days` | `7` | Age in working days (from `completed:`, weekends excluded) after which the startup sweep deletes a `done` item (recoverable from git). |
| `auto_commit_branches` | `["main", "master"]` | Branches on which the retention sweep (delete + commit) runs. A string names one branch; `"*"` allows any. On other branches nothing is deleted, so cleanup commits don't litter feature branches. |
| `review_auto_accept_branches` | `"*"` | Branches on which the review auto-accept sweep runs. Defaults to any branch (it only flips a task's own status). A string names one branch; a list names several. |
| `archive_enabled` | `true` (`false` with `team`) | Turns the automatic startup sweep off. Manual `build.py --archive` still works either way. |
| `nudge_at_tokens` | `120000` | Context size (real token count) at which the session-boundary nudge starts firing. |
| `nudge_every_tokens` | `25000` | How much further context has to grow before the nudge fires again. |
| `decisions` | `"ask"` | Who makes design decisions by default: `ask` = the agent asks you (`investigate` + `needs: decision`); `auto` = the agent decides and records an ADR (`Decided by: agent (auto)`) — for POCs and quick features. Override per epic or per task with a `decisions:` frontmatter field (task > epic > config). `auto` never covers pushing/deploying, spending, deleting data or anything outside the repo. |
| `require_deferral_links` | `false` | When `true`, `build.py` refuses to build if a `done`/`review` task has an unchecked subtask that doesn't name a filed task id (`T-0xx`) — deferred work has to be filed as a follow-up, not just left as a note. |

```json
{
  "team": false,
  "port": 3201,
  "review_after_days": 1,
  "review_auto_accept": true,
  "archive_after_days": 7,
  "archive_enabled": true,
  "auto_commit": true,
  "auto_commit_branches": ["main", "master"],
  "review_auto_accept_branches": "*",
  "nudge_at_tokens": 120000,
  "nudge_every_tokens": 25000,
  "decisions": "ask",
  "require_deferral_links": false
}
```

## Waiting on you: `needs:` and `decisions:`

An `investigate` task carries `needs:` — `research` (agent digs), `decision` (a design
choice), `external` (waiting outside the repo) or `input` (keys/access/data). The
`SessionStart` hook prints one line listing tasks that wait on *you* (`input`, plus
`decision` while the mode is `ask`); `research`/`external` stay quiet. A second `SessionStart` line lists tasks other live sessions have claimed. Task files also
get a `## Done when` section — the checks you test against at review time.

## Regenerating INDEX.md

```bash
python3 backlog/build.py             # rebuild INDEX.md (validates ids, statuses, deferral gate)
python3 backlog/build.py --new task  # print a fresh random id + created for a new task (or: epic)
python3 backlog/build.py --archive   # delete every done item now, then rebuild
python3 backlog/build.py --selftest  # run the inline self-checks
```

## Requirements

- Python 3.8+, standard library only — no `pip install` for either `build.py` or the
  board server.
- **Linux and macOS only** for the board server. `serve.py` daemonizes with
  `os.fork()`/`os.setsid()` and locks the session registry with `fcntl.flock` — both
  POSIX-only. On Windows the `SessionStart` hook doesn't start a board at all; the
  backlog skill itself (plain markdown + `build.py`) still works fine there.

## Design notes

- Frontmatter parsing is a small (~15-line) hand-rolled scalar parser, not YAML — every field
  in this format is a plain string, so a full parser would be dead dependency weight.
- Epic status is derived from its tasks, never set by hand, so it can't drift.
- The board server is plugin-only, never copied into the project (unlike `build.py`) —
  a clone without the plugin installed still has the raw `.md` files (and can
  regenerate `INDEX.md` with `build.py`), just no board.
- File watching is a 0.7s mtime poll, not `inotify` — one dependency-free `stat()`
  loop, plenty fast at backlog sizes this format is meant for.
- One vendored frontend file: `server/static/vendor/marked.min.js` (MIT licensed,
  https://github.com/markedjs/marked) — renders task/epic/ADR markdown bodies,
  including tables, in the drawer and ADR tab. Not npm `node_modules`-managed on
  purpose: it's a single static asset served alongside the rest of `server/static/`.

## Use in a real project

I built this to manage AI-agent work in a larger private project where tasks span many
Claude Code sessions. That is where the one-task-per-session rule, the `review` gate
and the handoff command came from.

## Contributing

Issues and pull requests are welcome. Run the checks locally with
`pip install pytest ruff`, then `python -m pytest` and `ruff check .`; CI runs the same
on Python 3.8 and 3.12. Keep it standard library only.

## License

MIT — see [LICENSE](LICENSE). The vendored `marked.min.js` (see Design notes) carries
its own MIT license from the upstream project.
