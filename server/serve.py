#!/usr/bin/env python3
"""Live board server for backlog-board. Stdlib only, no dependencies.

Serves a read-only web UI over backlog/epics/*.md + backlog/tasks/*.md + backlog/ADR.md,
with live reload over SSE when those files change on disk. Tasks are still edited by the
agent (or by hand) as markdown files — this server has no write endpoints.

Usage:
    python3 serve.py                  # find project root, daemonize, print URL
    python3 serve.py --root DIR       # explicit project root (dir containing the backlog data)
    python3 serve.py --dir NAME       # backlog data dirname, if not "backlog" (see .backlogrc.json)
    python3 serve.py --foreground     # stay attached, for debugging
    python3 serve.py --context-nudge  # UserPromptSubmit hook: warn on large context
    python3 serve.py --active-sessions  # SessionStart hook: name tasks other sessions have claimed
    python3 serve.py --selftest       # parser asserts + live SSE smoke test, no writes
"""
import os
import re
import sys
import json
import time
import fcntl
import signal
import socket
import socketserver
import subprocess
import argparse
import threading
import contextlib
import functools
import urllib.request
import urllib.error
from pathlib import Path
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 3201
CONFIG_FILENAME = "board.config.json"
SESSIONS_NAME = "backlog-sessions.json"  # multi-session registry + locks, see build.py
BUS_NAME = "backlog-bus.jsonl"  # multi-session message log
CLAIMS_NAME = "backlog-claims.json"  # live task claims, in the git common dir — see build.py
DECISION_MODES = ("ask", "auto")
NEEDS_VALUES = ("research", "decision", "external", "input")
SESSIONS_FILENAME = ".board-sessions"  # pids of the Claude processes with this project
                                        # open — kept separate from .board, which lives
                                        # and dies with the server process itself
NUDGE_FILENAME = ".board-nudge"        # last context-token count the context-nudge hook
                                        # already fired at, so it re-fires only every
                                        # nudge_every_tokens rather than on every prompt
DEFAULT_ARCHIVE_AFTER_DAYS = 7  # working days, weekends excluded
DEFAULT_REVIEW_AFTER_DAYS = 1   # working days, weekends excluded
DEFAULT_NUDGE_AT_TOKENS = 120_000
DEFAULT_NUDGE_EVERY_TOKENS = 25_000
TRANSCRIPT_TAIL_BYTES = 256 * 1024     # transcripts run to hundreds of MB; the last
                                        # assistant usage line is always near the end
DEFAULT_BACKLOG_DIRNAME = "backlog"
BACKLOG_DIR_MARKER = ".backlogrc.json"  # fixed name, lives at the project root, never
                                         # itself renamed — so it can always be found even
                                         # when the data dir's own name is taken by something
                                         # else in the project
POLL_INTERVAL_SECONDS = 0.7
ORPHAN_CHECK_SECONDS = 60  # how often the server checks that some Claude session still has it open
HEARTBEAT_SECONDS = 15

CHECKBOX_RE = re.compile(r"^\s*-\s*\[([ xX])\]", re.MULTILINE)
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)

STATIC_DIR = Path(__file__).resolve().parent / "static"


# ---- frontmatter/task parsing ----
# Mirrors skills/backlog/build.py's parser. Deliberately not imported from there — see
# reference/init.md: build.py is copied into each project so the backlog works without
# the plugin installed, so this file and that one must not depend on each other.

def parse_frontmatter(text):
    """Return (dict of scalar frontmatter fields, body). All values are plain strings —
    this format never nests, so a full YAML parser would be dead weight."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    fields = {}
    for line in m.group(1).splitlines():
        line = line.split("#", 1)[0].rstrip()  # inline comments, e.g. "status: todo # ..."
        if not line.strip() or ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, text[m.end():]


def _set_frontmatter_fields(path: Path, updates: dict):
    """Rewrite only the named frontmatter keys in `path`, in place — set an existing
    key's value or append a new one, leave every other line and the whole body
    byte-identical. The only writer of a task/epic file in this codebase (everything
    else here is read-only, see SKILL.md's "the board is read-only"); used exclusively
    by the review auto-accept sweep below to flip `status`/`completed` without a human
    hand-editing the file."""
    text = path.read_text()
    m = FRONTMATTER_RE.match(text)
    if not m:
        return  # not a task/epic file — nothing to do
    lines = m.group(1).splitlines()
    remaining = dict(updates)
    for i, line in enumerate(lines):
        key = line.split(":", 1)[0].strip()
        if key in remaining:
            lines[i] = f"{key}: {remaining.pop(key)}"
    lines.extend(f"{key}: {value}" for key, value in remaining.items())
    new_frontmatter = "---\n" + "\n".join(lines) + "\n---\n"
    path.write_text(new_frontmatter + text[m.end():])


def checkbox_progress(body):
    boxes = CHECKBOX_RE.findall(body)
    done = sum(1 for b in boxes if b.lower() == "x")
    return done, len(boxes)


def _id_key(item_id):
    """Legacy numeric ids sort numerically (T-9 < T-10 < T-1000, any digit count);
    anything else (random ids) sorts by its text."""
    m = re.match(r"([A-Za-z]+)-(\d+)$", item_id or "")
    return (m.group(1), int(m.group(2)), item_id) if m else (item_id or "", 0, item_id or "")


def _sort_key(item):
    """Creation order first (ISO date or datetime — plain strings sort correctly), then
    the id. Random ids carry no order, so `created` is the order."""
    return (str(item.get("created", "")), _id_key(item.get("id", "")))


def load_items(dir_path, kind):
    """rglob so any legacy archive/ subdir is still read until the sweep deletes it."""
    items = []
    if not dir_path.is_dir():
        return items
    for path in sorted(dir_path.rglob("*.md")):
        fields, body = parse_frontmatter(path.read_text())
        if "id" not in fields:
            continue  # not a task/epic file, skip silently
        done, total = checkbox_progress(body)
        if fields.get("status") == "inprogress":
            fields["status"] = "todo"  # alias: treated exactly like todo
        fields["_path"] = str(path)
        fields["_body"] = body
        fields["_done"] = done
        fields["_total"] = total
        fields["_kind"] = kind
        items.append(fields)
    return sorted(items, key=_sort_key)


def git_clean_tracked(path: Path) -> bool:
    """True only if path is git-tracked with no uncommitted changes — i.e. deleting it
    loses nothing, since git history still holds the content. Outside a repo: False."""
    def git(*args):
        return subprocess.run(["git", "-C", str(path.parent), *args],
                              capture_output=True, text=True)
    try:
        if git("ls-files", "--error-unmatch", path.name).returncode != 0:
            return False
        status = git("status", "--porcelain", "--", path.name)
    except OSError:
        return False
    return status.returncode == 0 and not status.stdout.strip()


def commit_sweep(backlog_dir: Path, paths):
    """Commit the files the sweep just deleted (pathspec-limited, so any other staged
    work is untouched). Returns "" on success, else git's error text so the caller can
    warn — the deletions are then left uncommitted in the working tree."""
    if not paths:
        return ""
    cwd = str(backlog_dir)
    names = [str(p) for p in paths]
    msg = f"Backlog tasks update {date.today().isoformat()}"
    try:
        subprocess.run(["git", "-C", cwd, "add", "-A", "--", *names],
                       capture_output=True, text=True, check=True)
        subprocess.run(["git", "-C", cwd, "commit", "-m", msg, "--", *names],
                       capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        return (e.stderr or e.stdout or "git failed").strip()
    except OSError as e:
        return str(e)
    return ""


GIT_BUSY_MARKERS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                    "REVERT_HEAD", "BISECT_LOG")


def git_context(backlog_dir: Path):
    """(branch, busy) for the repo holding backlog_dir. branch is None outside git or on a
    detached HEAD; busy is True mid rebase/merge/cherry-pick/revert/bisect, when writing
    or committing backlog files would tangle with the operation."""
    def git(*args):
        return subprocess.run(["git", "-C", str(backlog_dir), *args],
                              capture_output=True, text=True, check=False)
    try:
        gd = git("rev-parse", "--absolute-git-dir")
        if gd.returncode != 0:
            return None, False
        branch = git("symbolic-ref", "-q", "--short", "HEAD")
    except OSError:
        return None, False
    busy = any((Path(gd.stdout.strip()) / m).exists() for m in GIT_BUSY_MARKERS)
    detached = branch.returncode != 0
    return (None if detached else branch.stdout.strip()), busy or detached


def _branch_list(v, default):
    return default if v is None else [v] if isinstance(v, str) else [str(x) for x in v]


def configured_auto_commit_branches(backlog_dir: Path):
    """{"auto_commit_branches": ["main", "master"]}: the retention sweep (delete + commit)
    only runs on these branches, so cleanup commits don't litter feature branches. A
    string is accepted for one branch; "*" allows any branch."""
    return _branch_list(_read_config(backlog_dir).get("auto_commit_branches"), ["main", "master"])


def configured_review_branches(backlog_dir: Path):
    """{"review_auto_accept_branches": "*"}: branches the review auto-accept sweep runs
    on. Defaults to any branch — it only flips a task's own status, and a parallel agent
    working on a task/<id> branch still wants its stale review accepted. Same shapes as
    auto_commit_branches."""
    return _branch_list(_read_config(backlog_dir).get("review_auto_accept_branches"), ["*"])


def _branch_allowed(branch, allowed) -> bool:
    return branch is None or "*" in allowed or branch in allowed


def configured_auto_commit(backlog_dir: Path) -> bool:
    """{"auto_commit": bool} in board.config.json; default True."""
    return _flag(backlog_dir, "auto_commit")


def remove_empty_archive_dirs(backlog_dir: Path):
    for sub in ("tasks", "epics"):
        d = backlog_dir / sub / "archive"
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()


def derive_epic_status(epic, tasks):
    own = [t for t in tasks if t.get("epic") == epic["id"]]
    if not own:
        return epic.get("status", "todo")
    statuses = {t.get("status", "todo") for t in own}
    if statuses == {"done"}:
        return "done"
    if "doing" in statuses:
        return "doing"
    if "investigate" in statuses:
        return "investigate"
    # every task is either accepted or awaiting acceptance, none still in flight
    if "review" in statuses and statuses <= {"done", "review"}:
        return "review"
    return "todo"


# ---- root detection ----

def resolve_backlog_dirname(root: Path, override=None) -> str:
    """Name of the backlog data directory within `root`. Precedence: explicit override
    (--dir) > BACKLOG_DIR_MARKER's "dir" > "backlog". Lets a project rename the data dir
    when "backlog" itself collides with something else already in the project."""
    if override:
        return override
    marker = root / BACKLOG_DIR_MARKER
    if not marker.is_file() and (root / ".git").is_file():  # linked worktree: marker is gitignored
        main = _main_equivalent(root)
        marker = main / BACKLOG_DIR_MARKER if main else marker
    if marker.is_file():
        try:
            name = json.loads(marker.read_text()).get("dir")
            if name:
                return name
        except (OSError, ValueError):
            pass
    return DEFAULT_BACKLOG_DIRNAME


def find_project_root(start: Path, dir_override=None):
    """Walk up from `start` for a directory whose (possibly configured) backlog dirname
    has a tasks/ subdir. Returns (project_root, backlog_dirname), or (None, None)."""
    cur = start.resolve()
    for _ in range(64):
        dirname = resolve_backlog_dirname(cur, dir_override)
        if (cur / dirname / "tasks").is_dir():
            return cur, dirname
        if cur.parent == cur:
            return None, None
        cur = cur.parent
    return None, None


def _git(path: Path, *args):
    """stdout of `git -C path ...`, or None outside git / on any failure."""
    try:
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


@functools.lru_cache(maxsize=None)
def _main_equivalent(path: Path):
    """`path`'s counterpart in the repo's main worktree when `path` sits in a linked
    worktree (gitignored config and the rename marker don't exist in a fresh one), else
    None. build.py has the same helper — the two files never import each other."""
    out = _git(path, "rev-parse", "--git-common-dir", "--show-toplevel")
    if not out:
        return None
    common, _, top = out.strip().partition("\n")
    common = (path / common).resolve()
    if common.name != ".git" or not top:
        return None
    try:
        main = common.parent / path.resolve().relative_to(Path(top).resolve())
    except ValueError:
        return None
    return main if main != path.resolve() else None


def _read_config(backlog_dir: Path) -> dict:
    """Parse board.config.json, if present — in a linked worktree with none of its own,
    the main worktree's. Empty dict on any problem (missing file, bad JSON) so callers
    fall back to their own defaults instead of crashing the launcher."""
    config_path = backlog_dir / CONFIG_FILENAME
    if not config_path.is_file():
        main = _main_equivalent(backlog_dir)
        config_path = main / CONFIG_FILENAME if main else config_path
    if not config_path.is_file():
        return {}
    try:
        return json.loads(config_path.read_text())
    except (ValueError, OSError):
        return {}


def _flag(backlog_dir: Path, key: str) -> bool:
    """An automation switch that defaults on for a solo user and off with
    {"team": true} (every teammate's board would otherwise sweep, auto-accept and
    commit on their own machine). An explicit value for the key always wins."""
    cfg = _read_config(backlog_dir)
    v = cfg.get(key)
    return (not cfg.get("team")) if v is None else bool(v)


def configured_port(backlog_dir: Path):
    """Read {"port": N} from board.config.json, if present."""
    port = _read_config(backlog_dir).get("port")
    try:
        return int(port) if port is not None else None
    except (ValueError, TypeError):
        return None


def configured_host(backlog_dir: Path) -> str:
    """Read {"host": "0.0.0.0"} from board.config.json — the bind address. Defaults to
    loopback; the board has no auth, so anything wider exposes it to that network."""
    return str(_read_config(backlog_dir).get("host") or "127.0.0.1")


def configured_archive_days(backlog_dir: Path):
    """Read {"archive_after_days": N} from board.config.json, if present."""
    days = _read_config(backlog_dir).get("archive_after_days")
    try:
        return int(days) if days is not None else None
    except (ValueError, TypeError):
        return None


def configured_archive_enabled(backlog_dir: Path) -> bool:
    """Read {"archive_enabled": bool} from board.config.json. Defaults to True — the
    automatic startup sweep runs unless explicitly turned off."""
    return _flag(backlog_dir, "archive_enabled")


def configured_review_days(backlog_dir: Path):
    """Read {"review_after_days": N} from board.config.json, if present."""
    days = _read_config(backlog_dir).get("review_after_days")
    try:
        return int(days) if days is not None else None
    except (ValueError, TypeError):
        return None


def configured_review_auto_accept(backlog_dir: Path) -> bool:
    """Read {"review_auto_accept": bool} from board.config.json. Defaults to True — a
    `review` task left untouched auto-promotes to `done` after review_after_days unless
    explicitly turned off (a hard human-gate for anyone who wants one)."""
    return _flag(backlog_dir, "review_auto_accept")


def configured_decisions(backlog_dir: Path) -> str:
    """Read {"decisions": "ask"|"auto"} from board.config.json — who makes design
    decisions by default. "ask" (default, also any bad value) = the agent asks the
    user; "auto" = the agent decides and records an ADR. A task's or its epic's own
    `decisions:` frontmatter overrides this, see effective_decisions."""
    v = str(_read_config(backlog_dir).get("decisions", "ask")).lower()
    return v if v in DECISION_MODES else "ask"


def effective_decisions(task, epics_by_id, default: str) -> str:
    """task `decisions:` > its epic's > the config default."""
    for src in (task, epics_by_id.get(task.get("epic"), {})):
        v = str(src.get("decisions", "")).lower()
        if v in DECISION_MODES:
            return v
    return default


def waiting_on_user(tasks, epics, default: str):
    """investigate tasks only the human can unblock: needs=input (keys/access/data —
    never delegable) or needs=decision while the effective mode is "ask". A missing
    or unknown `needs:` counts as input — loud beats silently stalled."""
    epics_by_id = {e.get("id"): e for e in epics}
    out = []
    for t in tasks:
        if t.get("status") != "investigate":
            continue
        needs = str(t.get("needs", "")).lower()
        if needs not in NEEDS_VALUES:
            needs = "input"
        if needs == "input" or (needs == "decision"
                                and effective_decisions(t, epics_by_id, default) == "ask"):
            out.append(t)
    return out


def waiting_summary(backlog_dir: Path):
    """SessionStart hook path: one line naming tasks that wait on the user. No stdout
    at all when there are none — this runs in every project at every session start."""
    waiting = waiting_on_user(load_items(backlog_dir / "tasks", "task"),
                              load_items(backlog_dir / "epics", "epic"),
                              configured_decisions(backlog_dir))
    if not waiting:
        return
    names = ", ".join(f"{t.get('id', '?')} ({t.get('title', '')})" for t in waiting)
    message = (f"Backlog: {len(waiting)} task{'s' if len(waiting) != 1 else ''} wait"
               f"{'' if len(waiting) != 1 else 's'} on you — {names}.")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": message}}))


# ---- live claims (written by build.py --claim; read-only here) ----

def _runtime_path(backlog_dir: Path, name: str, fallback: str) -> Path:
    """Runtime state lives in the git common dir (shared by worktrees); see build.py."""
    out = _git(backlog_dir, "rev-parse", "--git-common-dir")
    if out and out.strip():
        return (backlog_dir / out.strip()).resolve() / name
    return backlog_dir / fallback


def live_claims(backlog_dir: Path) -> dict:
    """{task_id: claim} for claims whose Claude process is still alive."""
    path = _runtime_path(backlog_dir, CLAIMS_NAME, ".claims")
    try:
        claims = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {t: c for t, c in claims.items()
            if isinstance(c, dict) and (not c.get("pid") or _pid_alive(c["pid"]))}


IDLE_SECS = 30 * 60  # keep equal to build.py


def _idle_secs(info: dict) -> float:
    """Seconds since the host session transcript last changed — mtime only, contents are
    never read and the path is never sent to the board."""
    try:
        return max(0.0, time.time() - os.stat(info["transcript"]).st_mtime)
    except (KeyError, OSError, TypeError):
        return 0.0


def read_bus(backlog_dir: Path, limit: int = 100) -> dict:
    """Multi-session bus state for the dashboard (written by build.py): live sessions
    (lead first), held locks, last `limit` messages."""
    try:
        data = json.loads(_runtime_path(backlog_dir, SESSIONS_NAME, ".sessions").read_text())
    except (OSError, ValueError):
        data = {}

    def live(d):
        return {k: v for k, v in (d or {}).items()
                if isinstance(v, dict) and (not v.get("pid") or _pid_alive(v["pid"]))}
    sessions, locks = live(data.get("sessions")), live(data.get("locks"))
    claims = live_claims(backlog_dir)
    idle = {k: _idle_secs(v) for k, v in sessions.items()}
    # same rule as build.py _lead: oldest ACTIVE session leads, else oldest live
    pool = {k: v for k, v in sessions.items() if idle[k] <= IDLE_SECS} or sessions
    lead = min(pool, key=lambda k: (pool[k].get("started", ""), k), default=None)
    try:
        lines = _runtime_path(backlog_dir, BUS_NAME, ".bus").read_text().splitlines()[-limit:]
    except OSError:
        lines = []
    msgs = []
    for ln in lines:
        try:
            msgs.append(json.loads(ln))
        except ValueError:
            pass
    return {
        "lead": lead,
        "sessions": [
            {"key": k, "lead": k == lead, "branch": s.get("branch", ""), "path": s.get("path", ""),
             "session_id": s.get("session_id", ""), "started": s.get("started", ""),
             "idle": int(idle[k]),
             "tasks": sorted(t for t, c in claims.items()
                             if (s.get("pid") and c.get("pid") == s["pid"])
                             or (s.get("session_id") and c.get("session_id") == s["session_id"]))}
            for k, s in sorted(sessions.items(), key=lambda kv: (kv[0] != lead, kv[1].get("started", "")))],
        "locks": [{"name": n, "branch": v.get("branch", ""), "since": v.get("since", ""),
                   "note": v.get("note", "")} for n, v in sorted(locks.items())],
        "messages": msgs,
    }


# Bash commands that change the checkout, containers or database. ponytail: regex heuristic,
# a miss only delays the peer reminder to the next write.
WRITE_CMD_RE = re.compile(
    r"\bgit\s+(checkout|switch|commit|merge|rebase|reset|stash|pull)\b"
    r"|\bdocker[ -]compose\b.*\b(up|down|restart|run)\b|\bdocker\s+(restart|rm|stop|run)\b"
    r"|\bmake\s+(up|down)\b|manage\.py\s+migrate\b|(^|[;&|]\s*)(rm|mv)\s|\bsed\s+-i"
    r"|(?<![0-9&])>(?!&|\s*/dev/null)")


def _write_target(payload: dict):
    """What a PreToolUse call is about to change (file path or command), or None for a read."""
    name, inp = payload.get("tool_name"), payload.get("tool_input") or {}
    if name in ("Edit", "Write", "NotebookEdit"):
        return str(inp.get("file_path") or inp.get("notebook_path") or name)
    cmd = str(inp.get("command", "")) if name == "Bash" else ""
    return " ".join(cmd.split())[:80] if cmd and WRITE_CMD_RE.search(cmd) else None


def _peer_reminder_due(backlog_dir: Path) -> bool:
    """True when a live session other than ours exists that ours was not yet told about.
    Reads only the small sessions file, so a session working alone pays one JSON read."""
    try:
        data = json.loads(_runtime_path(backlog_dir, SESSIONS_NAME, ".sessions").read_text())
    except (OSError, ValueError):
        return False
    sessions = data.get("sessions") or {}
    pid = current_claude_pid()
    me = str(pid) if pid else (_hook_stdin_field("session_id") or "manual")
    others = {k for k, v in sessions.items()
              if k != me and isinstance(v, dict) and (not v.get("pid") or _pid_alive(v["pid"]))}
    return bool(others - set((sessions.get(me) or {}).get("nudged") or []))


def bus_hook(backlog_dir: Path, event: str):
    """Forward a hook event to build.py (sole writer of the bus). A fresh worktree has no
    gitignored build.py, so use the main worktree's, pointed at this worktree's backlog dir
    via BACKLOG_DIR. PreToolUse forwards only a write while a peer is new to this session
    (build.py then introduces the peers); PostToolUse only a SendMessage, logged for the
    board. Subagent calls are skipped: a subagent shares its parent's session, and reading
    would advance the parent's cursor so the parent never sees the messages."""
    extra = {}
    if event == "SessionEnd" and _hook_stdin_field("reason") == "clear":
        return
    if event in ("PreToolUse", "UserPromptSubmit") and _hook_stdin_field("agent_id"):
        return
    if event == "PreToolUse":
        target = _write_target(_hook_stdin_payload())
        if not target or not _peer_reminder_due(backlog_dir):
            return
        extra["BACKLOG_TOOL_TARGET"] = target
    elif event == "PostToolUse":
        inp = _hook_stdin_field("tool_input") or {}
        if _hook_stdin_field("tool_name") != "SendMessage" or not isinstance(inp, dict):
            return
        event = "SendMessage"
        extra["BACKLOG_MSG_TO"] = str(inp.get("to", ""))
        extra["BACKLOG_MSG_TEXT"] = (str(inp.get("message") or "") or
                                     "(asks to be told when this session is idle)")[:300]
    build = backlog_dir / "build.py"
    if not build.is_file():
        main = _main_equivalent(backlog_dir)
        build = main / "build.py" if main else build
        if not build.is_file():
            return
    env = dict(os.environ, BACKLOG_DIR=str(backlog_dir), **extra)
    sid = _hook_stdin_field("session_id")
    if sid:
        env.setdefault("CLAUDE_CODE_SESSION_ID", sid)
    if _hook_stdin_field("transcript_path"):
        env["BACKLOG_TRANSCRIPT"] = str(_hook_stdin_field("transcript_path"))
    try:
        r = subprocess.run([sys.executable, str(build), "--hook", event], capture_output=True,
                           text=True, timeout=4, check=False, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return
    if r.stdout:
        print(r.stdout, end="")


def active_sessions(backlog_dir: Path):
    """SessionStart hook path: one line naming tasks other live sessions are on, so this
    session knows it isn't alone. Silent when there are none."""
    mine = current_claude_pid()
    others = {t: c for t, c in live_claims(backlog_dir).items() if c.get("pid") != mine}
    if not others:
        return
    names = ", ".join(f"{t} ({c.get('branch', '?')})" for t, c in sorted(others.items()))
    message = (f"Backlog: {len(others)} other session(s) active — {names}. Claim a task with "
               f"`build.py --claim` before starting it; a shared checkout means use a worktree.")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": message}}))


def configured_nudge_at_tokens(backlog_dir: Path) -> int:
    """Read {"nudge_at_tokens": N} from board.config.json — context size the
    context-nudge hook starts firing at. Falls back to DEFAULT_NUDGE_AT_TOKENS on any
    missing/bad value, same non-crashing shape as the other configured_* accessors."""
    value = _read_config(backlog_dir).get("nudge_at_tokens")
    try:
        return int(value) if value is not None else DEFAULT_NUDGE_AT_TOKENS
    except (ValueError, TypeError):
        return DEFAULT_NUDGE_AT_TOKENS


def configured_nudge_every_tokens(backlog_dir: Path) -> int:
    """Read {"nudge_every_tokens": N} — how much further context has to grow before the
    hook fires again, once past nudge_at_tokens."""
    value = _read_config(backlog_dir).get("nudge_every_tokens")
    try:
        return int(value) if value is not None else DEFAULT_NUDGE_EVERY_TOKENS
    except (ValueError, TypeError):
        return DEFAULT_NUDGE_EVERY_TOKENS


def _parse_date_field(raw):
    """`date.fromisoformat` on a frontmatter value, None on anything missing or
    unparseable — shared by every age-gated field below."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _completed_date(item):
    """Best-effort date an item became done, for retention purposes. Prefers an explicit
    `completed:` field (set by the backlog skill — or the review auto-accept sweep below
    — when status flips to done), falls back to `updated:`, then None if neither parses —
    callers treat None as "not eligible for age-based archiving yet" rather than guessing
    from file mtime, which any unrelated edit would reset."""
    for key in ("completed", "updated"):
        parsed = _parse_date_field(item.get(key))
        if parsed is not None:
            return parsed
    return None


def _business_days_since(start: date, end: date) -> int:
    """Weekday count strictly between start and end, exclusive of start, weekends never
    counted — retention runs in working days, not calendar days."""
    days = 0
    current = start
    while current < end:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days += 1
    return days


def _epic_completed_date(epic, own_tasks):
    """An epic rarely gets its own `completed:`/`updated:` bump when its last task
    finishes — status is derived, not hand-set. Fall back to the latest completed date
    among its own tasks (the epic is "done" no earlier than its last task finished)."""
    direct = _completed_date(epic)
    if direct is not None:
        return direct
    dates = [d for t in own_tasks if (d := _completed_date(t)) is not None]
    return max(dates) if dates else None


def archive_stale_done(backlog_dir: Path, min_age_days: int):
    """Delete status:done tasks/epics older than min_age_days (working days, weekends
    excluded). Git history is the archive, so only git-tracked, clean files are removed.
    This is the server's automatic startup sweep — age-gated, unlike build.py's manual
    --archive (immediate/unconditional)."""
    epics = load_items(backlog_dir / "epics", "epic")
    tasks = load_items(backlog_dir / "tasks", "task")
    for e in epics:
        e["status"] = derive_epic_status(e, tasks)
    today = date.today()
    removed = []
    for item in tasks + epics:
        if item.get("status") != "done":
            continue
        if item.get("_kind") == "epic":
            own_tasks = [t for t in tasks if t.get("epic") == item.get("id")]
            completed = _epic_completed_date(item, own_tasks)
        else:
            completed = _completed_date(item)
        if completed is None or _business_days_since(completed, today) < min_age_days:
            continue
        src = Path(item["_path"])
        if not git_clean_tracked(src):
            continue
        src.unlink()
        removed.append(src)
    remove_empty_archive_dirs(backlog_dir)
    return removed


def promote_stale_review(backlog_dir: Path, min_age_days: int):
    """Auto-accept: flip status:review tasks older than min_age_days (working days,
    since `updated:` — a human editing the review notes bumps that and buys another
    day) to status:done, stamping `completed:` as the sweep itself, not the skill's
    "set completed: on done" convention this replaces for the auto-accepted path. The
    review lane is the human-supervision gate this whole status exists for — see
    `review_auto_accept` in board.config.json for turning this into a hard gate that
    never auto-promotes. Epics never carry `status: review` directly (derived only),
    so only tasks are ever promoted here."""
    tasks = load_items(backlog_dir / "tasks", "task")
    today = date.today()
    promoted = []
    for t in tasks:
        if t.get("status") != "review":
            continue
        since = _parse_date_field(t.get("updated"))
        if since is None or _business_days_since(since, today) < min_age_days:
            continue
        _set_frontmatter_fields(Path(t["_path"]), {
            "status": "done",
            "completed": today.isoformat(),
        })
        promoted.append(t["id"])
    return promoted


def _run_sweeps(backlog_dir: Path):
    """Startup (and daily, see BoardState._maybe_daily_sweep) age-gated writes: promote
    stale review -> done first, then delete stale done, so a task promoted
    this pass can't also archive in the same pass (its completed: is today).
    Does nothing mid rebase/merge or on a detached HEAD (it would tangle with the
    operation). Each sweep also has its own branch list: review_auto_accept_branches
    (default any) and auto_commit_branches (default main/master). Resumes at the next
    session start."""
    branch, busy = git_context(backlog_dir)
    if busy:
        return
    if (configured_review_auto_accept(backlog_dir)
            and _branch_allowed(branch, configured_review_branches(backlog_dir))):
        days = configured_review_days(backlog_dir)
        if days is None:
            days = DEFAULT_REVIEW_AFTER_DAYS
        promoted = promote_stale_review(backlog_dir, days)
        if promoted:
            print(f"backlog board: auto-accepted {len(promoted)} review item(s) "
                  f"({', '.join(promoted)}) after {days}+ day(s)")

    if not configured_archive_enabled(backlog_dir):
        return
    if not _branch_allowed(branch, configured_auto_commit_branches(backlog_dir)):
        return  # retention deletes and commits, so it only runs on the configured branches
    days = configured_archive_days(backlog_dir)
    if days is None:
        days = DEFAULT_ARCHIVE_AFTER_DAYS
    removed = archive_stale_done(backlog_dir, days)
    if removed:
        print(f"backlog board: deleted {len(removed)} item(s) done for {days}+ day(s) (in git history)")
        if configured_auto_commit(backlog_dir):
            err = commit_sweep(backlog_dir, removed)
            if err:
                print(f"backlog board: WARNING — deleted files could not be committed "
                      f"({err}); they are deleted in your working tree, commit them yourself")


GITIGNORE_CONTENT = (
    "# backlog-board: only markdown content here is version-controlled — everything\n"
    "# else is generated, local runtime state, or copied-in tooling. See SKILL.md.\n"
    "# INDEX.md is generated too (rebuilt at session start), so it is not committed.\n"
    "*\n!.gitignore\n!*.md\n!*/\nINDEX.md\n"
)


def ensure_gitignore(backlog_dir: Path, project_root: Path):
    """Keep backlog/.gitignore enforcing "only .md files committed here" — written/
    overwritten wholesale every run so it self-heals against drift or manual deletion,
    no separate install step. Also appends a .backlogrc.json line to the project's own
    root .gitignore, but only when that marker actually exists and isn't already listed
    — read-check-append only, that file is shared project territory, never rewritten.
    Mirrors build.py's own copy (see this file's module docstring on why the two never
    import each other), except it can reference BACKLOG_DIR_MARKER directly."""
    gi = backlog_dir / ".gitignore"
    if not gi.is_file() or gi.read_text() != GITIGNORE_CONTENT:
        gi.write_text(GITIGNORE_CONTENT)

    marker = project_root / BACKLOG_DIR_MARKER
    if marker.is_file():
        root_gi = project_root / ".gitignore"
        existing = root_gi.read_text() if root_gi.is_file() else ""
        if BACKLOG_DIR_MARKER not in existing:
            sep = "" if not existing or existing.endswith("\n") else "\n"
            with root_gi.open("a") as f:
                f.write(f"{sep}{BACKLOG_DIR_MARKER}\n")


def sync_build_py(backlog_dir: Path):
    """Overwrite <backlog_dir>/build.py with the plugin's own copy, so a plugin update
    reaches every project on its next session start. build.py is gitignored; the plugin
    is its canonical source. No-op if the project has no backlog dir or it's identical."""
    src = Path(__file__).resolve().parent.parent / "skills" / "backlog" / "build.py"
    dest = backlog_dir / "build.py"
    if not backlog_dir.is_dir() or not src.is_file():
        return
    if not dest.is_file() or dest.read_bytes() != src.read_bytes():
        dest.write_bytes(src.read_bytes())


# ---- state: one project's backlog/, watched for changes ----

class BoardState:
    """Owns one project's backlog/ dir: loads it on request, polls it for changes on a
    background thread, and wakes any waiting SSE handlers via a Condition when something
    changed. One instance per server process."""

    def __init__(self, project_root: Path, backlog_dir: Path):
        self.project_root = project_root
        self.backlog_dir = backlog_dir
        self.version = 0
        self.condition = threading.Condition()
        self._snapshot = {}
        # the caller (run_foreground/launch_detached) already ran _run_sweeps once
        # before constructing this — today's sweep is done, only a later day needs one
        self._last_sweep_day = date.today()
        self.on_orphan = None  # set by serve_with_lifecycle: stops the HTTP server
        self._last_orphan_check = time.monotonic()
        self._had_sessions = False
        self._empty_checks = 0
        self._poll_once(bump=False)  # establish baseline, don't count it as a "change"

    def _fingerprint(self):
        fp = {}
        for sub in ("epics", "tasks"):
            d = self.backlog_dir / sub
            if not d.is_dir():
                continue
            for path in d.rglob("*.md"):
                st = path.stat()
                fp[str(path)] = (st.st_mtime_ns, st.st_size)
        adr = self.backlog_dir / "ADR.md"
        if adr.is_file():
            st = adr.stat()
            fp[str(adr)] = (st.st_mtime_ns, st.st_size)
        # claims / sessions / bus change without any .md changing — watch them too
        for name, fb in ((CLAIMS_NAME, ".claims"), (SESSIONS_NAME, ".sessions"), (BUS_NAME, ".bus")):
            try:
                st = _runtime_path(self.backlog_dir, name, fb).stat()
                fp[name] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        return fp

    def _poll_once(self, bump=True):
        # ponytail: mtime poll, not inotify — fine at backlog sizes we've seen (tens of
        # files); switch to a filesystem-events lib only if a backlog gets big enough
        # for 0.7s polling to be noticeably slow.
        fp = self._fingerprint()
        changed = fp != self._snapshot
        self._snapshot = fp
        if changed and bump:
            with self.condition:
                self.version += 1
                self.condition.notify_all()
        return changed

    def _maybe_daily_sweep(self):
        """Re-run the promote/archive sweeps once per calendar day the server stays up.
        _run_sweeps otherwise only fires at process startup, but the server is reused
        across sessions (see SKILL.md's "The board") — a board left running for a week
        would never promote or archive anything without this. No timer thread: this is
        a cheap date comparison piggybacked on the existing poll loop."""
        today = date.today()
        if today == self._last_sweep_day:
            return
        self._last_sweep_day = today
        _run_sweeps(self.backlog_dir)

    def orphan_check(self) -> bool:
        """True when every Claude session registered with this server has died without a
        SessionEnd (kill -9, closed terminal), seen on two checks in a row — one check
        could fall between a new session's start and its registration. A server started
        by hand outside Claude never registered a session and never stops this way."""
        try:
            pids = json.loads((self.backlog_dir / SESSIONS_FILENAME).read_text()).get("pids", [])
        except (OSError, ValueError, AttributeError):
            pids = []
        self._had_sessions = self._had_sessions or bool(pids)
        orphaned = self._had_sessions and not any(_pid_alive(int(p)) for p in pids)
        self._empty_checks = self._empty_checks + 1 if orphaned else 0
        return self._empty_checks >= 2

    def watch_forever(self, stop_event: threading.Event):
        while not stop_event.is_set():
            self._maybe_daily_sweep()
            self._poll_once()
            if time.monotonic() - self._last_orphan_check >= ORPHAN_CHECK_SECONDS:
                self._last_orphan_check = time.monotonic()
                if self.orphan_check() and self.on_orphan:
                    self.on_orphan()
                    return
            stop_event.wait(POLL_INTERVAL_SECONDS)

    def build_state_dict(self):
        epics = load_items(self.backlog_dir / "epics", "epic")
        tasks = load_items(self.backlog_dir / "tasks", "task")
        for e in epics:
            e["status"] = derive_epic_status(e, tasks)
        adr_path = self.backlog_dir / "ADR.md"
        adr_text = adr_path.read_text() if adr_path.is_file() else ""

        def rel(p):
            return os.path.relpath(p, self.backlog_dir)

        review_days = configured_review_days(self.backlog_dir)
        if review_days is None:
            review_days = DEFAULT_REVIEW_AFTER_DAYS
        default_decisions = configured_decisions(self.backlog_dir)
        epics_by_id = {e.get("id"): e for e in epics}
        claims = live_claims(self.backlog_dir)

        return {
            "root": str(self.project_root),
            "project": self.project_root.name,
            "version": self.version,
            "review_after_days": review_days,
            "review_auto_accept": configured_review_auto_accept(self.backlog_dir),
            "epics": [
                {"id": e.get("id", ""), "title": e.get("title", ""),
                 "status": e.get("status", "todo"), "created": e.get("created", ""),
                 "updated": e.get("updated", ""), "body": e.get("_body", ""),
                 "path": rel(e["_path"])}
                for e in epics
            ],
            "tasks": [
                {"id": t.get("id", ""), "title": t.get("title", ""),
                 "epic": t.get("epic", ""), "status": t.get("status", "todo"),
                 "priority": t.get("priority", "P3"), "created": t.get("created", ""),
                 "updated": t.get("updated", ""), "docs": t.get("docs", ""),
                 "session_id": claims.get(t.get("id"), {}).get("session_id") or t.get("session_id", ""),
                 "branch": claims.get(t.get("id"), {}).get("branch", ""),
                 "needs": t.get("needs", "") if t.get("status") == "investigate" else "",
                 "decisions": effective_decisions(t, epics_by_id, default_decisions),
                 "done": t["_done"], "total": t["_total"], "body": t.get("_body", ""),
                 "path": rel(t["_path"])}
                for t in tasks
            ],
            "adr": adr_text,
            "bus": read_bus(self.backlog_dir),
        }


# ---- HTTP handler ----

class BoardRequestHandler(BaseHTTPRequestHandler):
    server_version = "BacklogBoard/0.2"

    def log_message(self, format, *args):  # noqa: A002 — matches BaseHTTPRequestHandler's signature
        pass  # quiet — this is a local dev tool, not worth a log stream

    @property
    def state(self) -> BoardState:
        return self.server.board_state  # type: ignore[attr-defined]

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self._serve_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])
        if path == "/api/state":
            return self._serve_json(self.state.build_state_dict())
        if path == "/api/health":
            return self._serve_json({"ok": True, "root": str(self.state.project_root),
                                      "version": self.state.version})
        if path == "/api/events":
            return self._serve_events()
        self.send_error(404)

    def _serve_static(self, rel_path):
        target = (STATIC_DIR / rel_path).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            return self.send_error(404)
        content_type = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(target.suffix, "application/octet-stream")
        self._serve_file(target, content_type)

    def _serve_file(self, path: Path, content_type):
        if not path.is_file():
            return self.send_error(404)
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_json(self, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_events(self):
        state = self.state
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_sent = state.version
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                with state.condition:
                    state.condition.wait_for(lambda: state.version != last_sent,
                                              timeout=HEARTBEAT_SECONDS)
                    current = state.version
                if current != last_sent:
                    last_sent = current
                    payload = json.dumps({"version": current}).encode("utf-8")
                    self.wfile.write(b"event: change\ndata: " + payload + b"\n\n")
                else:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


# ---- server lifecycle ----

def write_board_file(backlog_dir: Path, pid: int, port: int):
    (backlog_dir / ".board").write_text(json.dumps({"pid": pid, "port": port}))


# ---- session registry: which Claude processes still have this project open ----

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # alive, just not ours to signal
    return True


def current_claude_pid():
    """PID of the Claude Code process that spawned us, from the CLAUDE_PID env var it
    sets for hooks and tool calls. None when serve.py is run by hand outside Claude —
    callers then leave the session registry alone entirely."""
    try:
        return int(os.environ.get("CLAUDE_PID", ""))
    except ValueError:
        return None


def _update_sessions(backlog_dir: Path, add=None, remove=None):
    """Read-modify-write <backlog_dir>/.board-sessions, returning the surviving pids.
    Dead pids are pruned on every call, so a session that was kill -9'd (no SessionEnd
    hook) doesn't pin the server forever. flock'd across the whole cycle: two Claude
    instances can start or exit at the same moment, and the lost update that would cause
    is exactly the "killed the board out from under a live session" bug this registry
    exists to prevent."""
    path = backlog_dir / SESSIONS_FILENAME
    with path.open("a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            pids = [int(p) for p in json.loads(f.read() or "{}").get("pids", [])]
        except (ValueError, TypeError, AttributeError):
            pids = []  # corrupt/hand-edited file: rebuild from scratch rather than crash
        pids = [p for p in pids if p not in (add, remove) and _pid_alive(p)]
        if add is not None:
            pids.append(add)
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"pids": pids}))
    return pids


def _register_current_session(backlog_dir: Path):
    pid = current_claude_pid()
    if pid is not None:
        _update_sessions(backlog_dir, add=pid)


def _clear_sessions(backlog_dir: Path):
    try:
        (backlog_dir / SESSIONS_FILENAME).unlink()
    except OSError:
        pass


_hook_stdin_cache = None  # sentinel: None = not yet read this process, {} = read and empty/absent


def _hook_stdin_payload():
    """The hook payload Claude Code writes to stdin, parsed once and cached — stdin is a
    stream, a second json.load() against it after the first would see EOF and silently
    return nothing. {} for a hand-run invocation (tty, or anything that isn't a JSON
    object) so callers can .get() it unconditionally. One real process only ever handles
    one hook invocation, so process-lifetime caching is safe there; selftest simulates
    several invocations in one process and resets this via _stdin_json below."""
    global _hook_stdin_cache
    if _hook_stdin_cache is None:
        payload = {}
        if not (sys.stdin is None or sys.stdin.isatty()):
            try:
                payload = json.load(sys.stdin)
            except (ValueError, OSError, AttributeError):
                payload = {}
        _hook_stdin_cache = payload if isinstance(payload, dict) else {}
    return _hook_stdin_cache


def _hook_stdin_field(name):
    """Value of `name` from the cached hook payload (see _hook_stdin_payload), or None."""
    return _hook_stdin_payload().get(name)


# ---- context-nudge: UserPromptSubmit hook warning when context is getting large ----

def _transcript_context_tokens(transcript_path) -> int:
    """Exact current context size, read from the transcript JSONL Claude Code already
    writes — not an estimate. Each assistant line's message.usage carries the token
    counts the model was actually charged for; the last one in the file is the current
    total (input + everything cached in either direction). Only the tail is read since
    a long-running session's transcript can reach hundreds of MB."""
    if not transcript_path:
        return 0
    path = Path(transcript_path)
    if not path.is_file():
        return 0
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - TRANSCRIPT_TAIL_BYTES))
            tail = f.read()
    except OSError:
        return 0
    for line in reversed(tail.split(b"\n")):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue  # first line after the seek cut may be a truncated fragment
        usage = (obj.get("message") or {}).get("usage")
        if obj.get("type") == "assistant" and isinstance(usage, dict):
            return (usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0))
    return 0


def _last_nudged_tokens(backlog_dir: Path) -> int:
    path = backlog_dir / NUDGE_FILENAME
    if not path.is_file():
        return 0
    try:
        return int(json.loads(path.read_text()).get("tokens", 0))
    except (OSError, ValueError, TypeError):
        return 0


def _write_nudged_tokens(backlog_dir: Path, tokens: int):
    (backlog_dir / NUDGE_FILENAME).write_text(json.dumps({"tokens": tokens}))


def context_nudge(backlog_dir: Path):
    """UserPromptSubmit hook path: warn once context is large *and* this session has a
    task actually in flight — silent otherwise (no stdout at all), since this hook runs
    on every prompt in every project, most of which have no backlog dir or nothing doing
    right now. When it does fire, the message goes out as hookSpecificOutput JSON — the
    format Claude Code's UserPromptSubmit hooks use to inject additionalContext; this is
    unconditional on --quiet, which only gates the earlier "no backlog dir" error path."""
    session_id = _hook_stdin_field("session_id")
    transcript_path = _hook_stdin_field("transcript_path")
    if not session_id or not transcript_path:
        return

    tokens = _transcript_context_tokens(transcript_path)
    threshold = configured_nudge_at_tokens(backlog_dir)
    if tokens < threshold:
        return

    tasks = load_items(backlog_dir / "tasks", "task")
    # status == "doing" only — an investigate task (open investigation: a decision,
    # a code dig, a websearch, see SKILL.md's "When a task or epic isn't ready") never
    # matches here, so investigating one never trips this threshold, by construction.
    mine = {t for t, c in live_claims(backlog_dir).items() if c.get("session_id") == session_id}
    doing = next((t for t in tasks if t.get("status") == "doing"
                  and (t.get("id") in mine or t.get("session_id") == session_id)), None)
    if doing is None:
        return

    every = configured_nudge_every_tokens(backlog_dir)
    if tokens - _last_nudged_tokens(backlog_dir) < every:
        return
    _write_nudged_tokens(backlog_dir, tokens)

    message = (f"Context ~{tokens // 1000}k. {doing.get('id', '?')} in flight — at next "
               f"stopping point, write the follow-up task and offer the session boundary.")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": message}}))


def probe_health(port, timeout=1.0):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _port_free(port: int) -> bool:
    """True if nothing is currently listening on 127.0.0.1:port. A fixed, predictable
    port is the whole point of backlog/board.config.json — silently picking a different
    one when it's taken would defeat that, so callers check this first and warn instead."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _port_busy_message(port: int, backlog_dir: Path) -> str:
    return (f"backlog board: port {port} is already in use by something else (not this "
            f"project's board) — not starting. Free the port, or set a different one in "
            f"{backlog_dir.name}/{CONFIG_FILENAME} (\"port\": N) or pass --port.")


class BoardHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn(host). On 0.0.0.0 that reverse DNS
        # lookup can take 5 s, so the SessionStart hook times out. Nothing reads the name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_server(project_root: Path, backlog_dir: Path, port: int):
    """Build the HTTPServer + its BoardState. Callers are expected to have already
    confirmed the port is free (_port_free) — this doesn't fall back to a different one."""
    state = BoardState(project_root, backlog_dir)
    httpd = BoardHTTPServer((configured_host(backlog_dir), port), BoardRequestHandler)
    httpd.board_state = state  # type: ignore[attr-defined]
    return httpd, state


def serve_with_lifecycle(httpd: ThreadingHTTPServer, state: BoardState):
    stop_event = threading.Event()
    state.on_orphan = httpd.shutdown  # called from the watch thread; serve_forever returns
    threading.Thread(target=state.watch_forever, args=(stop_event,), daemon=True).start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        stop_event.set()
        _cleanup(state)


def _cleanup(state: BoardState):
    board_file = state.backlog_dir / ".board"
    try:
        if board_file.is_file() and json.loads(board_file.read_text()).get("pid") == os.getpid():
            board_file.unlink()
    except OSError:
        pass


def stop_server(backlog_dir: Path, quiet: bool = False):
    """Kill the running board server for this project (SIGTERM the pid recorded in
    <backlog_dir>/.board) and remove that file. Doesn't wait for the process to actually
    exit — the file is the source of truth for "is a server registered here", and we
    own removing it, so there's nothing to race.

    Unconditional by design: an explicit "stop it now" overrides the session registry,
    which is also cleared so the next --session-end isn't a no-op against stale pids."""
    _clear_sessions(backlog_dir)
    board_file = backlog_dir / ".board"
    if not board_file.is_file():
        if not quiet:
            print(f"backlog board: not running (no {backlog_dir.name}/.board)", file=sys.stderr)
        return
    pid = None
    try:
        pid = json.loads(board_file.read_text()).get("pid")
    except (OSError, ValueError):
        pass
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # already dead
    try:
        board_file.unlink()
    except OSError:
        pass
    if not quiet:
        print(f"backlog board: stopped (pid {pid})" if pid else "backlog board: stopped")


def session_end(backlog_dir: Path, quiet: bool = False):
    """SessionEnd hook path: drop this Claude process from the session registry, and
    stop the server only if it was the last one holding this project open. Another
    session (another terminal tab on the same project) still registered means the board
    stays up — closing one window must not kill the board out from under the others.

    /clear also fires SessionEnd, immediately followed by a SessionStart that would
    start the server right back up; skip that case entirely rather than flap."""
    if _hook_stdin_field("reason") == "clear":
        return
    remaining = _update_sessions(backlog_dir, remove=current_claude_pid())
    if remaining:
        if not quiet:
            print(f"backlog board: left running — {len(remaining)} other session(s) "
                  f"still have this project open")
        return
    stop_server(backlog_dir, quiet=quiet)


def refresh_index(backlog_dir: Path):
    """Rebuild the gitignored INDEX.md (e.g. after a pull or merge changed task files).
    Prints build.py's complaint (duplicate ids, unknown status) so it surfaces at
    session start; stays silent on success."""
    build = backlog_dir / "build.py"
    if not build.is_file():
        return
    try:
        r = subprocess.run([sys.executable, str(build)], capture_output=True, text=True,
                           timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return
    if r.returncode != 0:
        print(f"backlog board: build.py failed — {(r.stderr or r.stdout).strip()}")


def run_foreground(project_root: Path, backlog_dir: Path, port: int):
    sync_build_py(backlog_dir)
    refresh_index(backlog_dir)
    existing = probe_health(port)
    if existing and existing.get("root") == str(project_root):
        _register_current_session(backlog_dir)
        print(f"http://127.0.0.1:{port}/  (reusing running server)")
        return
    if not _port_free(port):
        print(_port_busy_message(port, backlog_dir))
        return
    _run_sweeps(backlog_dir)
    ensure_gitignore(backlog_dir, project_root)
    _register_current_session(backlog_dir)
    httpd, state = make_server(project_root, backlog_dir, port)
    chosen_port = httpd.server_address[1]
    write_board_file(state.backlog_dir, os.getpid(), chosen_port)
    print(f"http://127.0.0.1:{chosen_port}/")
    serve_with_lifecycle(httpd, state)


def launch_detached(project_root: Path, backlog_dir: Path, port: int):
    """Fork once: parent prints the URL and returns immediately (so a slash command
    invoking this script completes), child setsid()s to detach from the controlling
    terminal and keeps serving after the parent's shell exits."""
    sync_build_py(backlog_dir)
    refresh_index(backlog_dir)
    existing = probe_health(port)
    if existing and existing.get("root") == str(project_root):
        _register_current_session(backlog_dir)
        print(f"http://127.0.0.1:{port}/  (reusing running server)")
        return
    if not _port_free(port):
        print(_port_busy_message(port, backlog_dir))
        return
    _run_sweeps(backlog_dir)
    ensure_gitignore(backlog_dir, project_root)
    _register_current_session(backlog_dir)

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid > 0:
        os.close(write_fd)
        with os.fdopen(read_fd) as r:
            line = r.readline().strip()
        if not line:
            print("backlog board: server failed to start", file=sys.stderr)
            sys.exit(1)
        chosen_port = int(line)
        write_board_file(backlog_dir, pid, chosen_port)
        print(f"http://127.0.0.1:{chosen_port}/")
        return

    # child: detach, then serve until killed (SessionEnd hook or manual --stop)
    os.close(read_fd)
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)

    httpd, state = make_server(project_root, backlog_dir, port)
    chosen_port = httpd.server_address[1]
    with os.fdopen(write_fd, "w") as w:
        w.write(f"{chosen_port}\n")
    serve_with_lifecycle(httpd, state)
    os._exit(0)


# ---- selftest ----

def _selftest_parsers():
    fm, body = parse_frontmatter(
        "---\nid: T-001\nstatus: todo\n---\n## Subtasks\n- [x] a\n- [ ] b\n"
    )
    assert fm == {"id": "T-001", "status": "todo"}, fm
    assert checkbox_progress(body) == (1, 2)

    assert _sort_key({"id": "T-9", "created": "2026-01-01"}) < _sort_key({"id": "T-10", "created": "2026-01-01"})
    assert _sort_key({"id": "T-zz", "created": "2026-01-01"}) < _sort_key({"id": "T-aa", "created": "2026-01-02T09:00"})

    epic = {"id": "E-001"}
    assert derive_epic_status(
        epic, [{"epic": "E-001", "status": "doing"}, {"epic": "E-001", "status": "todo"}]
    ) == "doing"
    assert derive_epic_status(epic, [{"epic": "E-001", "status": "done"}]) == "done"
    assert derive_epic_status(epic, []) == "todo"
    # investigate: outranks todo, but doing still wins over it
    assert derive_epic_status(
        epic, [{"epic": "E-001", "status": "investigate"}, {"epic": "E-001", "status": "todo"}]
    ) == "investigate"
    assert derive_epic_status(
        epic, [{"epic": "E-001", "status": "doing"}, {"epic": "E-001", "status": "investigate"}]
    ) == "doing"
    # task-less epic can carry investigate directly on its own frontmatter
    assert derive_epic_status({"id": "E-001", "status": "investigate"}, []) == "investigate"
    # review: every task accepted or awaiting acceptance, none still in flight
    assert derive_epic_status(
        epic, [{"epic": "E-001", "status": "review"}, {"epic": "E-001", "status": "done"}]
    ) == "review"
    assert derive_epic_status(epic, [{"epic": "E-001", "status": "review"}]) == "review"
    # doing still outranks review — an epic with one task still in flight isn't "review"
    assert derive_epic_status(
        epic, [{"epic": "E-001", "status": "review"}, {"epic": "E-001", "status": "doing"}]
    ) == "doing"


def _selftest_live():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "backlog" / "tasks").mkdir(parents=True)
        (root / "backlog" / "epics").mkdir(parents=True)
        (root / "backlog" / "tasks" / "T-001-x.md").write_text(
            "---\nid: T-001\nepic: E-001\nstatus: todo\ntitle: First\n---\n- [ ] a\n"
        )
        (root / "backlog" / "epics" / "E-001-x.md").write_text(
            "---\nid: E-001\ntitle: Only epic\n---\n"
        )

        httpd, state = make_server(root, root / "backlog", 0)
        port = httpd.server_address[1]
        stop_event = threading.Event()
        threading.Thread(target=state.watch_forever, args=(stop_event,), daemon=True).start()
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1},
                          daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3) as r:
                payload = json.loads(r.read().decode("utf-8"))
            assert len(payload["tasks"]) == 1, payload["tasks"]
            assert payload["tasks"][0]["id"] == "T-001"

            def write_new_task():
                time.sleep(0.3)
                (root / "backlog" / "tasks" / "T-002-y.md").write_text(
                    "---\nid: T-002\nepic: E-001\nstatus: todo\ntitle: Second\n---\n"
                )

            threading.Thread(target=write_new_task, daemon=True).start()

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events", timeout=5) as r:
                deadline = time.time() + 4
                saw_change = False
                while time.time() < deadline:
                    line = r.readline()
                    if not line:
                        break
                    if line.startswith(b"event: change"):
                        saw_change = True
                        break
                assert saw_change, "no SSE change event within timeout"
        finally:
            httpd.shutdown()
            httpd.server_close()


def _selftest_custom_dirname():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / BACKLOG_DIR_MARKER).write_text(json.dumps({"dir": "dev-tracker"}))
        (root / "dev-tracker" / "tasks").mkdir(parents=True)
        (root / "dev-tracker" / "epics").mkdir(parents=True)

        found_root, found_dirname = find_project_root(root)
        assert found_root == root.resolve(), found_root
        assert found_dirname == "dev-tracker", found_dirname

        # --dir override wins even over the marker file (checked directly — an override
        # naming a dir that doesn't exist correctly fails the walk, tested separately below)
        assert resolve_backlog_dirname(root, override="something-else") == "something-else"

        # walking up from a nested cwd still finds it
        nested = root / "some" / "nested" / "cwd"
        nested.mkdir(parents=True)
        found_root2, found_dirname2 = find_project_root(nested)
        assert found_root2 == root.resolve(), found_root2
        assert found_dirname2 == "dev-tracker", found_dirname2

        # an override naming a dir that doesn't actually exist correctly fails the walk
        assert find_project_root(root, dir_override="nonexistent-name") == (None, None)

        # no marker, no override -> plain "backlog" default, and none exists here
        with tempfile.TemporaryDirectory() as tmp2:
            assert find_project_root(Path(tmp2)) == (None, None)


def _selftest_business_days_since():
    # Mon Aug 10 2026 -> Fri Aug 14: 4 business days, no weekend crossed.
    assert _business_days_since(date(2026, 8, 10), date(2026, 8, 14)) == 4
    # Fri Aug 14 -> Mon Aug 17: 1 business day, weekend excluded from the count.
    assert _business_days_since(date(2026, 8, 14), date(2026, 8, 17)) == 1
    # Fri Aug 14 -> Sun Aug 16: 0 business days, entirely weekend.
    assert _business_days_since(date(2026, 8, 14), date(2026, 8, 16)) == 0
    # same day -> 0
    assert _business_days_since(date(2026, 8, 14), date(2026, 8, 14)) == 0


def _git_commit_all(repo: Path):
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)


def _selftest_archive_retention():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        T = backlog_dir / "tasks"
        T.mkdir(parents=True)
        (backlog_dir / "epics").mkdir()
        old = (date.today() - timedelta(days=30)).isoformat()
        recent = (date.today() - timedelta(days=1)).isoformat()
        (T / "T-001-old.md").write_text(f"---\nid: T-001\nepic: E-001\nstatus: done\ncompleted: {old}\n---\n")
        (T / "T-002-recent.md").write_text(f"---\nid: T-002\nepic: E-001\nstatus: done\ncompleted: {recent}\n---\n")
        (T / "T-003-nodate.md").write_text("---\nid: T-003\nepic: E-001\nstatus: done\n---\n")
        (backlog_dir / "epics" / "E-001-x.md").write_text("---\nid: E-001\ntitle: Test\n---\n")

        # outside a git repo nothing is deleted (no history to recover from)
        assert archive_stale_done(backlog_dir, min_age_days=3) == []
        _git_commit_all(Path(tmp))
        assert {p.name for p in archive_stale_done(backlog_dir, min_age_days=3)} == {"T-001-old.md"}
        assert (T / "T-002-recent.md").exists() and (T / "T-003-nodate.md").exists()
        assert (backlog_dir / "epics" / "E-001-x.md").exists()  # newest child is recent
        # uncommitted edit -> not deleted
        (T / "T-002-recent.md").write_text(f"---\nid: T-002\nepic: E-001\nstatus: done\ncompleted: {old}\n---\n")
        assert {p.name for p in archive_stale_done(backlog_dir, min_age_days=3)} == {"E-001-x.md"}
        assert (T / "T-002-recent.md").exists()
        _git_commit_all(Path(tmp))
        assert {p.name for p in archive_stale_done(backlog_dir, min_age_days=3)} == {"T-002-recent.md"}


def _selftest_commit_sweep_and_inprogress():
    import tempfile
    # commit_sweep uses the ambient git identity (none on CI runners): supply one
    ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    saved = {k: os.environ.get(k) for k in ident}
    os.environ.update(ident)
    try:
        _selftest_commit_sweep_body(tempfile)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _selftest_commit_sweep_body(tempfile):
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        T = backlog_dir / "tasks"
        T.mkdir(parents=True)
        old = (date.today() - timedelta(days=30)).isoformat()
        (T / "T-001-old.md").write_text(f"---\nid: T-001\nstatus: done\ncompleted: {old}\n---\n")
        (T / "T-002-ip.md").write_text("---\nid: T-002\nstatus: inprogress\n---\n")
        assert load_items(T, "task")[1]["status"] == "todo"  # inprogress == todo
        _git_commit_all(Path(tmp))
        _run_sweeps(backlog_dir)
        def git(*a):
            return subprocess.run(["git", "-C", tmp, *a], capture_output=True, text=True).stdout.strip()
        assert not (T / "T-001-old.md").exists() and (T / "T-002-ip.md").exists()
        assert git("log", "-1", "--format=%s") == f"Backlog tasks update {date.today().isoformat()}"
        assert git("status", "--porcelain") == ""


def _selftest_archive_toggle():
    import tempfile
    from datetime import timedelta
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        (backlog_dir / "tasks").mkdir(parents=True)
        (backlog_dir / "epics").mkdir(parents=True)
        old_date = (date.today() - timedelta(days=10)).isoformat()
        (backlog_dir / "tasks" / "T-001-old.md").write_text(
            f"---\nid: T-001\nepic: E-001\nstatus: done\ncompleted: {old_date}\n---\n"
        )

        _git_commit_all(Path(tmp))
        assert configured_archive_enabled(backlog_dir) is True  # no config file -> default on

        (backlog_dir / CONFIG_FILENAME).write_text(json.dumps({"archive_enabled": False}))
        assert configured_archive_enabled(backlog_dir) is False
        _run_sweeps(backlog_dir)
        assert (backlog_dir / "tasks" / "T-001-old.md").exists()  # sweep skipped, nothing moved

        (backlog_dir / CONFIG_FILENAME).write_text(
            json.dumps({"archive_enabled": True, "archive_after_days": 3})
        )
        assert configured_archive_enabled(backlog_dir) is True
        _run_sweeps(backlog_dir)
        assert not (backlog_dir / "tasks" / "T-001-old.md").exists()  # now swept


def _selftest_frontmatter_write():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "T-001-x.md"
        original = (
            "---\nid: T-001\nepic: E-001\nstatus: review\nupdated: 2026-08-10\n"
            "title: Something # inline comment preserved\n---\n"
            "## Context\nBody text, untouched.\n- [x] a\n- [ ] b\n"
        )
        path.write_text(original)

        _set_frontmatter_fields(path, {"status": "done", "completed": "2026-08-17"})
        fields, body = parse_frontmatter(path.read_text())
        assert fields["status"] == "done", fields
        assert fields["completed"] == "2026-08-17", fields
        # untouched keys survive exactly, including the one carrying an inline comment
        assert fields["id"] == "T-001" and fields["epic"] == "E-001", fields
        assert fields["updated"] == "2026-08-10", fields
        assert body == "## Context\nBody text, untouched.\n- [x] a\n- [ ] b\n", repr(body)

        # appending a key that wasn't present at all
        _set_frontmatter_fields(path, {"session_id": "sess-a"})
        fields2, _ = parse_frontmatter(path.read_text())
        assert fields2["session_id"] == "sess-a", fields2
        assert fields2["status"] == "done", fields2  # earlier write still holds


def _selftest_review_promotion():
    import tempfile
    from datetime import timedelta
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        (backlog_dir / "tasks").mkdir(parents=True)
        (backlog_dir / "epics").mkdir(parents=True)
        stale_date = (date.today() - timedelta(days=10)).isoformat()  # well past 1 working day
        fresh_date = date.today().isoformat()

        (backlog_dir / "tasks" / "T-001-stale.md").write_text(
            f"---\nid: T-001\nepic: E-001\nstatus: review\nupdated: {stale_date}\n---\n"
        )
        (backlog_dir / "tasks" / "T-002-fresh.md").write_text(
            f"---\nid: T-002\nepic: E-001\nstatus: review\nupdated: {fresh_date}\n---\n"
        )

        promoted = promote_stale_review(backlog_dir, min_age_days=1)
        assert promoted == ["T-001"], promoted

        fields1, _ = parse_frontmatter((backlog_dir / "tasks" / "T-001-stale.md").read_text())
        assert fields1["status"] == "done", fields1
        assert fields1["completed"] == date.today().isoformat(), fields1

        fields2, _ = parse_frontmatter((backlog_dir / "tasks" / "T-002-fresh.md").read_text())
        assert fields2["status"] == "review", fields2  # too recent, untouched

        # promoted-this-pass never archives in the same pass: completed: is today,
        # which is under any positive archive_after_days
        _run_sweeps(backlog_dir)  # review_auto_accept defaults on, archive defaults on
        assert (backlog_dir / "tasks" / "T-001-stale.md").exists()
        assert not (backlog_dir / "tasks" / "archive" / "T-001-stale.md").exists()

        # re-running is a no-op — already done, not stale enough to archive yet
        assert promote_stale_review(backlog_dir, min_age_days=1) == []


def _selftest_review_auto_accept_toggle():
    import tempfile
    from datetime import timedelta
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        (backlog_dir / "tasks").mkdir(parents=True)
        (backlog_dir / "epics").mkdir(parents=True)
        stale_date = (date.today() - timedelta(days=10)).isoformat()
        (backlog_dir / "tasks" / "T-001-stale.md").write_text(
            f"---\nid: T-001\nepic: E-001\nstatus: review\nupdated: {stale_date}\n---\n"
        )

        (backlog_dir / CONFIG_FILENAME).write_text(json.dumps({"review_auto_accept": False}))
        assert configured_review_auto_accept(backlog_dir) is False
        _run_sweeps(backlog_dir)
        fields, _ = parse_frontmatter((backlog_dir / "tasks" / "T-001-stale.md").read_text())
        assert fields["status"] == "review", fields  # gate held, no auto-promotion

        (backlog_dir / CONFIG_FILENAME).write_text(
            json.dumps({"review_auto_accept": True, "review_after_days": 1})
        )
        _run_sweeps(backlog_dir)
        fields2, _ = parse_frontmatter((backlog_dir / "tasks" / "T-001-stale.md").read_text())
        assert fields2["status"] == "done", fields2


def _selftest_refresh_index():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        (backlog_dir / "tasks").mkdir(parents=True)
        (backlog_dir / "epics").mkdir()
        refresh_index(backlog_dir)  # no build.py yet -> no-op
        assert not (backlog_dir / "INDEX.md").exists()
        sync_build_py(backlog_dir)
        refresh_index(backlog_dir)
        assert (backlog_dir / "INDEX.md").is_file()


def _selftest_sync_build_py():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        sync_build_py(backlog_dir)  # no backlog dir -> no-op, no crash
        assert not backlog_dir.exists()
        backlog_dir.mkdir()
        (backlog_dir / "build.py").write_text("stale")
        sync_build_py(backlog_dir)
        plugin_copy = Path(__file__).resolve().parent.parent / "skills" / "backlog" / "build.py"
        assert (backlog_dir / "build.py").read_bytes() == plugin_copy.read_bytes()


def _selftest_ensure_gitignore():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        project_root = Path(tmp)
        backlog_dir = project_root / "backlog"
        backlog_dir.mkdir()

        ensure_gitignore(backlog_dir, project_root)
        gi_path = backlog_dir / ".gitignore"
        assert gi_path.read_text() == GITIGNORE_CONTENT

        mtime_before = gi_path.stat().st_mtime_ns
        ensure_gitignore(backlog_dir, project_root)
        assert gi_path.stat().st_mtime_ns == mtime_before  # unchanged content -> no rewrite

        # .backlogrc.json at the project root -> exactly one line appended to root
        # .gitignore, existing unrelated content left untouched, repeats don't duplicate
        (project_root / ".gitignore").write_text("some_other_tool_output/\n")
        (project_root / BACKLOG_DIR_MARKER).write_text('{"dir": "backlog"}')
        ensure_gitignore(backlog_dir, project_root)
        root_gi_text = (project_root / ".gitignore").read_text()
        assert "some_other_tool_output/" in root_gi_text
        assert root_gi_text.count(BACKLOG_DIR_MARKER) == 1, root_gi_text
        ensure_gitignore(backlog_dir, project_root)
        assert (project_root / ".gitignore").read_text().count(BACKLOG_DIR_MARKER) == 1


def _selftest_sessions():
    import tempfile
    import subprocess
    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp)
        finished = subprocess.Popen(["true"])
        finished.wait()  # reaped -> its pid is definitely not alive anymore
        live_a, live_b = os.getpid(), os.getppid()

        assert _update_sessions(backlog_dir, add=live_a) == [live_a]
        assert _update_sessions(backlog_dir, add=live_a) == [live_a]  # no duplicate
        assert _update_sessions(backlog_dir, add=live_b) == [live_a, live_b]

        # a session that died without running its SessionEnd hook is pruned
        _update_sessions(backlog_dir, add=finished.pid)
        assert _update_sessions(backlog_dir) == [live_a, live_b]

        # one of two sessions exiting -> the other still holds the project open
        assert _update_sessions(backlog_dir, remove=live_b) == [live_a]
        # last one out -> empty -> session_end() stops the server
        assert _update_sessions(backlog_dir, remove=live_a) == []

        # corrupt registry rebuilds instead of crashing the hook
        (backlog_dir / SESSIONS_FILENAME).write_text("not json{")
        assert _update_sessions(backlog_dir, add=live_a) == [live_a]

        # run by hand, outside Claude: nothing registered at all
        saved = os.environ.pop("CLAUDE_PID", None)
        try:
            assert current_claude_pid() is None
            _register_current_session(backlog_dir)
            assert _update_sessions(backlog_dir) == [live_a]
        finally:
            if saved is not None:
                os.environ["CLAUDE_PID"] = saved

        _clear_sessions(backlog_dir)
        assert not (backlog_dir / SESSIONS_FILENAME).exists()
        _clear_sessions(backlog_dir)  # already gone -> no-op, not an error


def _selftest_decisions_and_waiting():
    import io
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        bd = Path(tmp) / "backlog"
        (bd / "tasks").mkdir(parents=True)
        (bd / "epics").mkdir()
        assert configured_decisions(bd) == "ask"
        (bd / CONFIG_FILENAME).write_text('{"decisions": "bogus"}')
        assert configured_decisions(bd) == "ask"
        (bd / CONFIG_FILENAME).write_text('{"decisions": "auto"}')
        assert configured_decisions(bd) == "auto"

        # precedence: task > epic > config
        epics = {"E-1": {"decisions": "ask"}, "E-2": {}}
        assert effective_decisions({"epic": "E-1"}, epics, "auto") == "ask"
        assert effective_decisions({"epic": "E-1", "decisions": "auto"}, epics, "ask") == "auto"
        assert effective_decisions({"epic": "E-2"}, epics, "auto") == "auto"

        def task(i, status, needs=None, extra=""):
            n = f"needs: {needs}\n" if needs else ""
            (bd / "tasks" / f"T-{i}-x.md").write_text(
                f"---\nid: T-{i}\ntitle: t{i}\nepic: E-2\nstatus: {status}\n{n}{extra}---\n")

        def summary():
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                waiting_summary(bd)
            return buf.getvalue()

        (bd / CONFIG_FILENAME).write_text('{"decisions": "ask"}')
        task(1, "investigate", "research")
        task(2, "investigate", "external")
        task(3, "todo", "input")           # needs only counts while investigating
        assert summary() == ""
        task(4, "investigate", "input")
        task(5, "investigate")             # missing needs -> treated as input
        task(6, "investigate", "decision")  # ask mode -> waits on user
        out = summary()
        assert all(f"T-{i}" in out for i in (4, 5, 6)) and "T-1 " not in out, out
        assert "SessionStart" in out and "3 tasks wait on you" in out, out

        # auto mode: decision tasks no longer wait on the user; input still does
        (bd / CONFIG_FILENAME).write_text('{"decisions": "auto"}')
        out = summary()
        assert "T-4" in out and "T-5" in out and "T-6" not in out, out
        # per-task override back to ask
        task(6, "investigate", "decision", "decisions: ask\n")
        assert "T-6" in summary()


def _selftest_context_nudge():
    import io
    import tempfile

    def transcript(tmp, tokens, session_id="sess-a"):
        """One assistant line carrying the given total context-token count."""
        path = Path(tmp) / "transcript.jsonl"
        line = {
            "type": "assistant", "sessionId": session_id,
            "message": {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 0,
                                   "cache_read_input_tokens": tokens}},
        }
        path.write_text(json.dumps(line) + "\n")
        return path

    def run(backlog_dir, stdin_obj):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with _stdin_json(stdin_obj):
                context_nudge(backlog_dir)
        return buf.getvalue()

    with tempfile.TemporaryDirectory() as tmp:
        backlog_dir = Path(tmp) / "backlog"
        (backlog_dir / "tasks").mkdir(parents=True)
        assert _transcript_context_tokens(str(transcript(tmp, 150_000))) == 150_000
        assert _transcript_context_tokens("/no/such/file") == 0
        assert _transcript_context_tokens(None) == 0

        (backlog_dir / "tasks" / "T-001-x.md").write_text(
            "---\nid: T-001\nepic: E-001\nstatus: doing\nsession_id: sess-a\n---\n"
        )

        # below threshold -> silent
        low = transcript(tmp, 50_000)
        assert run(backlog_dir, {"session_id": "sess-a", "transcript_path": str(low)}) == ""

        # over threshold, matching doing task -> fires, names the task
        high = transcript(tmp, 150_000)
        out = run(backlog_dir, {"session_id": "sess-a", "transcript_path": str(high)})
        assert "T-001" in out and "additionalContext" in out, out

        # immediately re-firing below nudge_every_tokens -> silent
        assert run(backlog_dir, {"session_id": "sess-a", "transcript_path": str(high)}) == ""

        # task belongs to a different session -> silent even over threshold
        other = transcript(tmp, 150_000, session_id="sess-b")
        assert run(backlog_dir, {"session_id": "sess-b", "transcript_path": str(other)}) == ""

        # investigate task (open investigation) on this session, no doing task at all ->
        # silent even over threshold — the token limit never applies to an investigation
        (backlog_dir / "tasks" / "T-002-y.md").write_text(
            "---\nid: T-002\nepic: E-001\nstatus: investigate\nsession_id: sess-c\n---\n"
        )
        investigating = transcript(tmp, 150_000, session_id="sess-c")
        assert run(backlog_dir, {"session_id": "sess-c", "transcript_path": str(investigating)}) == ""

        # missing hook stdin fields -> silent, no crash
        assert run(backlog_dir, {}) == ""


@contextlib.contextmanager
def _stdin_json(obj):
    """Feed a JSON payload to _hook_stdin_field for the duration of the block, by
    swapping sys.stdin the same way Claude Code's hook invocation does (a pipe, not a
    tty). Also resets the module-level stdin cache on both sides — selftest calls this
    multiple times in one process, standing in for what's normally one process per
    real hook invocation."""
    import io
    global _hook_stdin_cache
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps(obj))
    _hook_stdin_cache = None
    try:
        yield
    finally:
        sys.stdin = old_stdin
        _hook_stdin_cache = None


def selftest():
    _selftest_parsers()
    _selftest_custom_dirname()
    _selftest_business_days_since()
    _selftest_archive_retention()
    _selftest_archive_toggle()
    _selftest_commit_sweep_and_inprogress()
    _selftest_frontmatter_write()
    _selftest_review_promotion()
    _selftest_review_auto_accept_toggle()
    _selftest_ensure_gitignore()
    _selftest_sync_build_py()
    _selftest_refresh_index()
    _selftest_sessions()
    _selftest_context_nudge()
    _selftest_decisions_and_waiting()
    _selftest_live()
    print("selftest OK")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Live board server for backlog-board.")
    parser.add_argument("--root", type=Path, default=None,
                         help="project root (dir containing the backlog data dir); "
                              "auto-detected from cwd if omitted")
    parser.add_argument("--dir", type=str, default=None,
                         help=f"backlog data dirname within the project root (default: "
                              f"\"{DEFAULT_BACKLOG_DIRNAME}\", or {BACKLOG_DIR_MARKER}'s "
                              f"\"dir\" if set) — use when that name collides with "
                              f"something else already in the project")
    parser.add_argument("--port", type=int, default=None,
                         help=f"defaults to the backlog dir's {CONFIG_FILENAME} \"port\" "
                              f"if set, else {DEFAULT_PORT}")
    parser.add_argument("--foreground", action="store_true",
                         help="stay attached instead of daemonizing (for debugging)")
    parser.add_argument("--stop", action="store_true",
                         help="stop the running board server for this project and exit, "
                              "unconditionally (reads/removes <backlog_dir>/.board) — the "
                              "manual \"shut it down now\"; see --session-end for the hook")
    parser.add_argument("--session-end", action="store_true",
                         help="SessionEnd hook path: deregister this Claude process and stop "
                              "the server only if no other session still has this project open")
    parser.add_argument("--context-nudge", action="store_true",
                         help="UserPromptSubmit hook path: warn once context is large and a "
                              "doing task belongs to this session — emits hookSpecificOutput "
                              "JSON when it fires, nothing otherwise")
    parser.add_argument("--waiting-summary", action="store_true",
                         help="SessionStart hook path: one line naming investigate tasks "
                              "that wait on the user (needs: input, or needs: decision in "
                              "ask mode) — emits hookSpecificOutput JSON, nothing otherwise")
    parser.add_argument("--active-sessions", action="store_true",
                         help="SessionStart hook path: one line naming tasks other live "
                              "sessions have claimed — emits hookSpecificOutput JSON, "
                              "nothing otherwise")
    parser.add_argument("--bus-hook", metavar="EVENT", default=None,
                         help="multi-session bus: forward a hook event (SessionStart, "
                              "UserPromptSubmit, PostToolUse, SessionEnd) to build.py — "
                              "emits hookSpecificOutput JSON when other sessions said something")
    parser.add_argument("--quiet", action="store_true",
                         help="exit 0 with no output for the \"no backlog dir found\" case, "
                              "and (with --stop/--session-end) the \"not running\" case — for a hook "
                              "that runs unconditionally across every project, most of which have "
                              "no backlog dir")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    if args.root:
        root = args.root.resolve()
        dirname = resolve_backlog_dirname(root, args.dir)
    else:
        root, dirname = find_project_root(Path.cwd(), args.dir)

    if root is None:
        if args.quiet:
            return
        probe_name = args.dir or DEFAULT_BACKLOG_DIRNAME
        print(f"backlog board: no {probe_name}/tasks/ found in this directory or any parent. "
              "Run backlog init first (see reference/init.md).", file=sys.stderr)
        sys.exit(1)
    assert dirname is not None  # implied by root being resolved, see find_project_root

    backlog_dir = root / dirname

    if args.context_nudge:
        return context_nudge(backlog_dir)

    if args.waiting_summary:
        return waiting_summary(backlog_dir)

    if args.active_sessions:
        return active_sessions(backlog_dir)

    if args.bus_hook:
        return bus_hook(backlog_dir, args.bus_hook)

    if args.session_end:
        return session_end(backlog_dir, quiet=args.quiet)

    if args.stop:
        return stop_server(backlog_dir, quiet=args.quiet)

    port: int = args.port if args.port is not None else (configured_port(backlog_dir) or DEFAULT_PORT)

    if args.foreground:
        run_foreground(root, backlog_dir, port)
    else:
        launch_detached(root, backlog_dir, port)


if __name__ == "__main__":
    main()
