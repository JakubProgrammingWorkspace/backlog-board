import os
import subprocess
import threading


def _env(monkeypatch, pid, sid):
    monkeypatch.setenv("CLAUDE_PID", str(pid))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)


def _sleeper():
    return subprocess.Popen(["sleep", "30"])


def test_join_lead_and_inbox(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        build.session_join(backlog)
        _env(monkeypatch, b.pid, "sb")
        build.session_join(backlog)
        data = build.read_sessions(backlog)
        assert data["lead"] == str(a.pid)  # oldest leads
        build.bus_append(backlog, "note", "hello from b")
        _env(monkeypatch, a.pid, "sa")
        texts = [m["text"] for m in build.inbox(backlog)]
        assert "hello from b" in texts
        assert build.inbox(backlog) == []  # cursor advanced: no duplicate delivery
        # lead dies -> next oldest takes over and it is announced
        a.kill()
        a.wait()
        assert build.read_sessions(backlog)["lead"] == str(b.pid)
        assert any(m["kind"] == "lead" for m in build.bus_read(backlog))
    finally:
        for p in (a, b):
            p.kill()


def test_lock_busy_and_prune(build, backlog, git_repo, monkeypatch, capsys):
    import pytest
    a, b = _sleeper(), _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        build.run_lock(backlog, "docker-tests", "full run")
        _env(monkeypatch, b.pid, "sb")
        with pytest.raises(SystemExit, match="busy"):
            build.run_lock(backlog, "docker-tests", "")
        a.kill()
        a.wait()  # holder dies -> lock freed
        build.run_lock(backlog, "docker-tests", "mine now")
    finally:
        for p in (a, b):
            p.kill()


def test_concurrent_append(build, backlog, git_repo, monkeypatch):
    _env(monkeypatch, os.getpid(), "s")
    ts = [threading.Thread(target=build.bus_append, args=(backlog, "note", str(i))) for i in range(30)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(build.bus_read(backlog)) == 30


def test_overlap_shared_checkout(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        build.session_join(backlog)
        _env(monkeypatch, b.pid, "sb")
        build.session_join(backlog)
        out = "\n".join(build.overlap_report(backlog, []))
        assert "shares this checkout" in out and "VERDICT: RISK" in out
    finally:
        for p in (a, b):
            p.kill()


def test_read_bus_for_dashboard(build, serve, backlog, git_repo, monkeypatch):
    a = _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        build.session_join(backlog)
        build.run_lock(backlog, "docker-tests", "run")
        bus = serve.read_bus(backlog)
        assert bus["lead"] == str(a.pid)
        assert bus["sessions"][0]["lead"] and bus["locks"][0]["name"] == "docker-tests"
        assert {m["kind"] for m in bus["messages"]} >= {"join", "lock"}
    finally:
        a.kill()


def test_overlap_worktree_and_db(build, backlog, git_repo, monkeypatch, tmp_path):
    git_repo("commit", "-q", "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    git_repo("worktree", "add", "-q", "-b", "task/x", str(wt))
    (wt / "a.py").write_text("x")
    a = _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        # other session in the worktree: same file planned -> WARN (merge conflict), not RISK
        wtb = wt / "backlog"
        (wtb / "tasks").mkdir(parents=True)
        build.session_join(wtb)
        build.run_lock(wtb, "docker-tests", "suite", db="testdb")
        b = _sleeper()
        _env(monkeypatch, b.pid, "sb")
        out = build.overlap_report(backlog, ["a.py"])
        assert any(x.startswith("WARN") and "a.py" in x for x in out)
        assert out[-1].startswith("VERDICT: WARN")
        # touching db files while their db is in use and no own db declared -> RISK
        out = build.overlap_report(backlog, ["migrations/001.sql"])
        assert out[-1].startswith("VERDICT: RISK") and any("testdb" in x for x in out)
        # own isolated db -> no db risk
        out = build.overlap_report(backlog, ["migrations/001.sql"], db="mine")
        assert not any(x.startswith("RISK") for x in out)
        b.kill()
    finally:
        a.kill()


# ---- round 2 scenarios ----

def _join_as(build, backlog, monkeypatch, proc, sid):
    _env(monkeypatch, proc.pid, sid)
    build.session_join(backlog)


def test_unknown_cursor_and_burst_are_capped(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        _join_as(build, backlog, monkeypatch, b, "sb")
        for i in range(100):
            build.bus_append(backlog, "note", f"n{i} " + "x" * 500)
        _env(monkeypatch, a.pid, "sa")
        # simulate a trimmed-away cursor
        build.update_sessions(backlog, lambda d: d["sessions"][str(a.pid)].update(cursor="m-gone"))
        assert len(build.inbox(backlog)) == build.FIRST_SEEN
        _env(monkeypatch, b.pid, "sb")
        build.update_sessions(backlog, lambda d: d["sessions"][str(b.pid)].update(cursor=None))
        # cursor None also means "unknown": never replay the whole log
        lines = build.render_messages(build.bus_read(backlog)[-100:])
        assert len(lines) <= build.MAX_INJECT + 1 and sum(map(len, lines)) < build.MAX_BLOCK + 400
        assert all(len(ln) < build.MAX_TEXT + 80 for ln in lines[:-1])
    finally:
        a.kill()
        b.kill()


def test_system_kinds_not_injected_and_unknown_kind_is_note(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        _join_as(build, backlog, monkeypatch, b, "sb")  # emits join (system) messages
        _env(monkeypatch, a.pid, "sa")
        assert build.inbox(backlog) == []  # join from b is dashboard-only
        _env(monkeypatch, b.pid, "sb")
        m = build.bus_append(backlog, "weird", "hi")
        assert m["kind"] == "note"
        _env(monkeypatch, a.pid, "sa")
        assert [x["text"] for x in build.inbox(backlog)] == ["hi"]
    finally:
        a.kill()
        b.kill()


def test_result_tagged_with_commit_and_reply_links(build, backlog, git_repo, monkeypatch):
    git_repo("commit", "-q", "--allow-empty", "-m", "init")
    _env(monkeypatch, os.getpid(), "s")
    r = build.bus_append(backlog, "result", "pytest green")
    assert r["commit"] and r["dirty"] in (True, False)
    build.run_bus(backlog, "--reply", [r["id"][:8], "thanks"])
    last = build.bus_read(backlog)[-1]
    assert last["kind"] == "reply" and last["reply_to"] == r["id"]


def test_idle_lead_is_skipped(build, backlog, git_repo, monkeypatch, tmp_path):
    a, b = _sleeper(), _sleeper()
    try:
        stale = tmp_path / "stale.jsonl"
        stale.write_text("{}")
        old = stale.stat().st_mtime - 3 * 3600
        os.utime(stale, (old, old))
        monkeypatch.setenv("BACKLOG_TRANSCRIPT", str(stale))
        _join_as(build, backlog, monkeypatch, a, "sa")  # oldest, but idle
        monkeypatch.delenv("BACKLOG_TRANSCRIPT")
        _join_as(build, backlog, monkeypatch, b, "sb")
        assert build.read_sessions(backlog)["lead"] == str(b.pid)
        os.utime(stale)  # a becomes active again -> seniority wins
        assert build.read_sessions(backlog)["lead"] == str(a.pid)
    finally:
        a.kill()
        b.kill()


def test_clear_keeps_seniority_and_cursor(build, backlog, git_repo, monkeypatch):
    a = _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "old-sid")
        before = build.read_sessions(backlog)["sessions"][str(a.pid)]
        _join_as(build, backlog, monkeypatch, a, "new-sid")  # /clear: same pid, new session id
        after = build.read_sessions(backlog)["sessions"][str(a.pid)]
        assert after["started"] == before["started"] and after["session_id"] == "new-sid"
        assert len(build.read_sessions(backlog)["sessions"]) == 1
    finally:
        a.kill()


def test_resume_new_pid_prunes_old(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sid")
        a.kill()
        a.wait()
        _join_as(build, backlog, monkeypatch, b, "sid")  # --resume: new pid, same session id
        assert list(build.read_sessions(backlog)["sessions"]) == [str(b.pid)]
    finally:
        b.kill()


def test_no_claude_pid_falls_back_to_session_id(build, backlog, git_repo, monkeypatch):
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "only-sid")
    build.session_join(backlog)
    assert list(build.read_sessions(backlog)["sessions"]) == ["only-sid"]


def test_hook_skips_subagent_and_falls_back_to_main_build(serve, build, backlog, git_repo, monkeypatch, tmp_path):
    git_repo("commit", "-q", "--allow-empty", "-m", "init")
    calls = []
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if "--hook" not in cmd:
            return real_run(cmd, **kw)
        calls.append((cmd, kw["env"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    # subagent payload: no delivery at all
    monkeypatch.setattr(serve, "_hook_stdin_cache", {"agent_id": "sub1", "session_id": "s"})
    serve.bus_hook(backlog, "UserPromptSubmit")
    assert calls == []
    # linked worktree without its own build.py -> main's copy, aimed at the worktree's backlog dir
    (backlog / "build.py").write_text("")
    wt = tmp_path / "wt"
    git_repo("worktree", "add", "-q", "-b", "task/y", str(wt))
    (wt / "backlog" / "tasks").mkdir(parents=True)
    monkeypatch.setattr(serve, "_hook_stdin_cache", {"session_id": "s", "transcript_path": "/t.jsonl"})
    serve.bus_hook(wt / "backlog", "UserPromptSubmit")
    cmd, env = calls[0]
    assert cmd[1] == str(backlog / "build.py")
    assert env["BACKLOG_DIR"] == str(wt / "backlog") and env["BACKLOG_TRANSCRIPT"] == "/t.jsonl"


def test_trim_keeps_valid_jsonl(build, backlog, git_repo, monkeypatch):
    _env(monkeypatch, os.getpid(), "s")
    monkeypatch.setattr(build, "BUS_KEEP", 10)
    for i in range(40):
        build.bus_append(backlog, "note", str(i))
    msgs = build.bus_read(backlog)
    assert 10 <= len(msgs) <= 13 and msgs[-1]["text"] == "39"


# ---- agents talk via SendMessage: peer intro, reminder before edits, log, branch ----

def _hook(build, backlog, event, capsys):
    capsys.readouterr()
    build.hook_output(backlog, event)
    return capsys.readouterr().out


def test_edit_reminder_same_checkout_once_then_on_new_peer(build, backlog, git_repo, monkeypatch, capsys):
    a, b, c = _sleeper(), _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        _join_as(build, backlog, monkeypatch, b, "sb")
        monkeypatch.setenv("BACKLOG_TOOL_TARGET", "app.py")
        out = _hook(build, backlog, "PreToolUse", capsys)
        assert "shares YOUR checkout" in out and "SendMessage" in out and "app.py" in out
        assert _hook(build, backlog, "PreToolUse", capsys) == ""  # told once
        _join_as(build, backlog, monkeypatch, c, "sc")
        _env(monkeypatch, b.pid, "sb")
        assert "Other agents work in this repo" in _hook(build, backlog, "PreToolUse", capsys)
    finally:
        for p in (a, b, c):
            p.kill()


def test_edit_reminder_other_worktree_and_alone(build, backlog, git_repo, monkeypatch, capsys, tmp_path):
    git_repo("commit", "-q", "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    git_repo("worktree", "add", "-q", "-b", "task/x", str(wt))
    (wt / "backlog" / "tasks").mkdir(parents=True)
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        assert _hook(build, backlog, "PreToolUse", capsys) == ""  # alone: silent
        _join_as(build, wt / "backlog", monkeypatch, b, "sb")
        _env(monkeypatch, a.pid, "sa")
        out = _hook(build, backlog, "PreToolUse", capsys)
        assert "task/x" in out and "shares YOUR checkout" not in out
    finally:
        a.kill()
        b.kill()


def test_session_start_introduces_peers(build, backlog, git_repo, monkeypatch, capsys):
    a, b = _sleeper(), _sleeper()
    try:
        _env(monkeypatch, a.pid, "sa")
        assert "Other agents" not in _hook(build, backlog, "SessionStart", capsys)
        _env(monkeypatch, b.pid, "sb")
        out = _hook(build, backlog, "SessionStart", capsys)
        assert "Other agents work in this repo" in out and "notify_when_idle" in out
    finally:
        a.kill()
        b.kill()


def test_sendmessage_is_logged_not_injected(build, backlog, git_repo, monkeypatch, capsys):
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        _join_as(build, backlog, monkeypatch, b, "sb")
        monkeypatch.setenv("BACKLOG_MSG_TO", "backlog-b9")
        monkeypatch.setenv("BACKLOG_MSG_TEXT", "starting docker tests, ~10 min")
        assert _hook(build, backlog, "SendMessage", capsys) == ""
        m = build.bus_read(backlog)[-1]
        assert m["kind"] == "msg" and m["to"] == "backlog-b9" and "docker" in m["text"]
        _env(monkeypatch, a.pid, "sa")
        assert build.inbox(backlog) == []  # the peer already got it through SendMessage
    finally:
        a.kill()
        b.kill()


def test_branch_change_updates_session(build, backlog, git_repo, monkeypatch, capsys):
    git_repo("commit", "-q", "--allow-empty", "-m", "init")
    a = _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        git_repo("checkout", "-q", "-b", "feat/x")
        _hook(build, backlog, "UserPromptSubmit", capsys)
        _hook(build, backlog, "UserPromptSubmit", capsys)
        assert build.read_sessions(backlog)["sessions"][str(a.pid)]["branch"] == "feat/x"
        changes = [m for m in build.bus_read(backlog) if m["kind"] == "branch-change"]
        assert [m["text"] for m in changes] == ["main -> feat/x"]
    finally:
        a.kill()


def test_serve_gates_pretooluse_and_forwards_sendmessage(serve, build, backlog, git_repo, monkeypatch):
    calls = []
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if "--hook" not in cmd:
            return real_run(cmd, **kw)
        calls.append((cmd[-1], kw["env"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    (backlog / "build.py").write_text("")
    a, b = _sleeper(), _sleeper()

    def call(event, **payload):
        monkeypatch.setattr(serve, "_hook_stdin_cache", dict(session_id="sa", **payload))
        serve.bus_hook(backlog, event)
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        call("PreToolUse", tool_name="Edit", tool_input={"file_path": "x.py"})
        assert calls == []  # alone: build.py never started
        _join_as(build, backlog, monkeypatch, b, "sb")
        _env(monkeypatch, a.pid, "sa")
        call("PreToolUse", tool_name="Bash", tool_input={"command": "ls -la"})
        assert calls == []  # a read is not a write
        call("PreToolUse", tool_name="Bash", tool_input={"command": "git checkout -b feat/y"})
        assert calls[-1][0] == "PreToolUse" and calls[-1][1]["BACKLOG_TOOL_TARGET"] == "git checkout -b feat/y"
        build.update_sessions(backlog, lambda d: d["sessions"][str(a.pid)].update(nudged=[str(b.pid)]))
        call("PreToolUse", tool_name="Edit", tool_input={"file_path": "x.py"})
        assert len(calls) == 1  # already told about b
        call("PostToolUse", tool_name="Read", tool_input={"file_path": "x.py"})
        call("PostToolUse", tool_name="SendMessage", tool_input={"to": "peer", "message": "done"})
        assert len(calls) == 2 and calls[-1][0] == "SendMessage"
        assert calls[-1][1]["BACKLOG_MSG_TO"] == "peer" and calls[-1][1]["BACKLOG_MSG_TEXT"] == "done"
    finally:
        a.kill()
        b.kill()


def test_killed_session_gets_leave_entry_once(build, backlog, git_repo, monkeypatch):
    a, b = _sleeper(), _sleeper()
    try:
        _join_as(build, backlog, monkeypatch, a, "sa")
        _join_as(build, backlog, monkeypatch, b, "sb")
        b.kill()
        b.wait()  # killed: no SessionEnd, no session_leave
        _env(monkeypatch, a.pid, "sa")
        build.read_sessions(backlog)
        build.read_sessions(backlog)
        gone = [m for m in build.bus_read(backlog) if m["kind"] == "leave"]
        assert len(gone) == 1 and gone[0]["session_id"] == "sb" and gone[0]["pid"] == b.pid
        assert "process gone" in gone[0]["text"]
    finally:
        a.kill()
