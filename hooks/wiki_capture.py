#!/usr/bin/env python3
"""Wiki capture hooks for Claude Code (Phase 3 of the context consolidation plan).

Subcommands (hook JSON on stdin):
  check       Stop: after substantive work, spawn a detached background writer (no main-context growth)
  autocommit  Stop (async): commit pending wiki changes; the repo pre-commit secret scan still runs
  selftest    run built-in checks

Trigger (decision Q12): at least 15 tool calls, or any DB query / WebFetch / WebSearch / Agent call,
since the last capture, AND at least 20 minutes since the last capture (or since the session was
first seen). The transcript is read incrementally from a stored byte offset.

The writer fired by `check` is a headless `claude -p` process (model sonnet) spawned
detached in its own session, so wiki writing never grows the main session context.
Compatible with /usr/bin/python3 (3.9).
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

WIKI_ROOT = "/Users/isal/.claude/wiki"
STATE_DIR = "/Users/isal/.claude/cache/wiki-capture"
USAGE_LOG = "/Users/isal/.claude/metrics/wiki-usage.jsonl"
MIN_TOOL_CALLS = 15
MIN_INTERVAL_SECONDS = 20 * 60
STRONG_TOOLS = {"WebFetch", "WebSearch", "Agent", "web_search", "spawn_agent", "multi_agent"}
STRONG_PREFIXES = ("mcp__dbhub",)

CLAUDE_BIN = "/Users/isal/.local/bin/claude"
CODEX_BIN = "/opt/homebrew/bin/codex"
WRITER_LOG = "/Users/isal/.claude/metrics/wiki-writer.log"
WRITER_LOCK = "/Users/isal/.claude/cache/wiki-capture/.writer.lock"
WRITER_COOLDOWN = 10 * 60

WRITE_BRIEF = """You are the wiki background writer for a Claude Code session that just did substantive work.

Session transcript (JSONL, read the tail): {transcript}
Session working directory: {cwd}
Tool calls since last capture: {tools}
Strong signal (DB query, web fetch, web search or agent report): {strong}

Read the tail of the transcript to see what happened, then decide whether anything is page-worthy for the wiki at /Users/isal/.claude/wiki.
- page-worthy: hard-won facts about external systems not recorded in any repo, decisions with rationale, recurring gotchas, repeated how-tos.
- not page-worthy: progress narration, one-off outputs, things already in git or a repo, raw data rows.

If something qualifies: search existing pages first (/usr/bin/grep -ril "<keyword>" /Users/isal/.claude/wiki --include='*.md'), update the matching page or create one with status: draft following the Page conventions in the save skill (English body, Indonesian aliases, org, one-sentence description). Never include credentials or personal data.
If nothing qualifies, do nothing. Do not ask questions. Write files directly under /Users/isal/.claude/wiki and stop."""

REASON = """Wiki capture check (automatic): since the last capture this session made {tools} tool calls{strong}.
Decide now whether anything is page-worthy for the wiki at /Users/isal/.claude/wiki:
- page-worthy: hard-won facts about external systems not recorded in any repo, decisions with their rationale, recurring gotchas, repeated how-tos
- not page-worthy: progress narration, one-off outputs, things already in git or a repo, raw data rows
If something qualifies: search existing pages first (/usr/bin/grep -ril "<keyword>" /Users/isal/.claude/wiki --include='*.md') and update the matching page; otherwise create a page with status: draft following the Page conventions in the save skill (English body, Indonesian aliases, org, one-sentence description). Never include credentials or personal data. Changes are committed automatically.
If nothing qualifies, reply with one short line saying so."""


def log_event(event, **fields):
    try:
        os.makedirs(os.path.dirname(USAGE_LOG), exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event}
        rec.update(fields)
        with open(USAGE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _state_path(session_id):
    return os.path.join(STATE_DIR, re.sub(r"[^A-Za-z0-9_\-]", "_", session_id or "unknown") + ".json")


def load_state(session_id, now):
    try:
        with open(_state_path(session_id), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"first_seen": now, "last_capture": None, "offset": 0, "tools": 0, "strong": False}


def save_state(session_id, state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = _state_path(session_id) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, _state_path(session_id))


def scan_transcript(path, offset):
    """Count tool calls in complete lines after `offset`. Returns (tools, strong, new_offset).

    Handles both Claude Code (`assistant`/`tool_use`) and Codex CLI
    (`response_item`/`function_call`) transcript shapes.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0, False, offset
    if size < offset:                      # transcript rewritten: start over
        offset = 0
    tools, strong = 0, False
    with open(path, "rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        return 0, False, offset
    for raw in chunk[: end + 1].splitlines():
        if b'"tool_use"' not in raw and b'"function_call"' not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        names = []
        if rec.get("type") == "assistant":                       # Claude Code shape
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    names.append(block.get("name"))
        elif rec.get("type") == "response_item":                 # Codex CLI shape
            pay = rec.get("payload")
            if isinstance(pay, dict) and pay.get("type") == "function_call":
                names.append(pay.get("name"))
        for name in names:
            tools += 1
            name = name if isinstance(name, str) else ""
            if name in STRONG_TOOLS or name.startswith(STRONG_PREFIXES):
                strong = True
    return tools, strong, offset + end + 1


def decide(state, tools, strong, new_offset, now):
    """Pure trigger logic. Returns (fire, state)."""
    state = dict(state)
    state["tools"] = state.get("tools", 0) + tools
    state["strong"] = bool(state.get("strong")) or strong
    state["offset"] = new_offset
    since = state.get("last_capture") or state.get("first_seen") or now
    worked = state["tools"] >= MIN_TOOL_CALLS or state["strong"]
    if worked and now - since >= MIN_INTERVAL_SECONDS:
        return True, state
    return False, state


def _writer_busy():
    try:
        return time.time() - os.path.getmtime(WRITER_LOCK) < WRITER_COOLDOWN
    except OSError:
        return False


def spawn_background_writer(payload, tools, strong, is_codex=False):
    """Fire a detached headless writer so wiki writing never grows the main context.

    Claude Code sessions use `claude -p`; Codex sessions (payload carries turn_id) use `codex exec`.
    """
    if _writer_busy():
        log_event("writer_skipped", reason="cooldown", session=payload.get("session_id"))
        return False
    os.makedirs(os.path.dirname(WRITER_LOCK), exist_ok=True)
    try:
        with open(WRITER_LOCK, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))
    except OSError:
        return False
    brief = WRITE_BRIEF.format(
        transcript=payload.get("transcript_path") or "",
        cwd=payload.get("cwd") or WIKI_ROOT,
        tools=tools, strong="yes" if strong else "no",
    )
    env = dict(os.environ, WIKI_CAPTURE_ACTIVE="1")
    if is_codex:
        argv = [CODEX_BIN, "exec", "--yolo", brief]
    else:
        argv = [CLAUDE_BIN, "-p", brief, "--dangerously-skip-permissions"]
    os.makedirs(os.path.dirname(WRITER_LOG), exist_ok=True)
    try:
        with open(WRITER_LOG, "a", encoding="utf-8") as logfh:
            subprocess.Popen(
                argv,
                cwd=WIKI_ROOT, env=env, stdin=subprocess.DEVNULL,
                stdout=logfh, stderr=logfh, start_new_session=True, close_fds=True,
            )
    except OSError as exc:
        log_event("writer_spawn_failed", error=type(exc).__name__)
        return False
    log_event("writer_spawned", tools=tools, strong=strong, session=payload.get("session_id"),
              codex=is_codex)
    return True


SPAWN = spawn_background_writer


def cmd_check(payload, now=None):
    now = now or time.time()
    if payload.get("stop_hook_active"):
        return 0
    if os.environ.get("WIKI_CAPTURE_ACTIVE"):   # the background writer must not spawn another writer
        return 0
    session = payload.get("session_id") or "unknown"
    is_codex = "turn_id" in payload                 # Codex Stop payload carries turn_id; Claude Code does not
    state = load_state(session, now)
    tools, strong, offset = scan_transcript(payload.get("transcript_path") or "", state.get("offset", 0))
    fire, state = decide(state, tools, strong, offset, now)
    if not fire:
        save_state(session, state)
        return 0
    n, s = state["tools"], state["strong"]
    state.update({"last_capture": now, "tools": 0, "strong": False})
    save_state(session, state)
    log_event("capture_trigger", session=session, tools=n, strong=s, codex=is_codex)
    SPAWN(payload, n, s, is_codex)
    return 0


def _git(*args):
    return subprocess.run(["git", "-C", WIKI_ROOT] + list(args), capture_output=True, text=True)


def cmd_autocommit(payload):
    if os.path.exists(os.path.join(WIKI_ROOT, ".git", "index.lock")):
        return 0                            # another git process (e.g. obsidian-git) is busy
    status = _git("status", "--porcelain")
    if status.returncode != 0 or not status.stdout.strip():
        return 0
    _git("add", "-A")
    stamp = time.strftime("%Y-%m-%d %H:%M")
    res = _git("commit", "-q", "-m", "docs: auto-commit wiki changes (%s)" % stamp)
    if res.returncode == 0:
        log_event("autocommit", session=payload.get("session_id"),
                  files=len(status.stdout.strip().splitlines()))
    else:
        _git("reset", "-q")                 # leave the working tree dirty, index clean
        log_event("autocommit_failed", session=payload.get("session_id"),
                  reason="pre-commit or git error")
    return 0


def selftest():
    global STATE_DIR, USAGE_LOG
    tmp = tempfile.mkdtemp()
    STATE_DIR, USAGE_LOG = os.path.join(tmp, "state"), os.path.join(tmp, "usage.jsonl")
    t0 = 1_000_000.0
    base = {"first_seen": t0, "last_capture": None, "offset": 0, "tools": 0, "strong": False}
    fire, st = decide(base, 20, False, 10, t0 + 60)
    assert not fire and st["tools"] == 20                     # too soon
    fire, st = decide(st, 0, False, 10, t0 + MIN_INTERVAL_SECONDS + 1)
    assert fire                                               # enough work and time
    fire, _ = decide(base, 3, False, 0, t0 + 3600)
    assert not fire                                           # time passed, little work
    fire, _ = decide(base, 1, True, 0, t0 + 3600)
    assert fire                                               # a DB query counts as substantive

    tr = os.path.join(tmp, "t.jsonl")
    def rec(name):
        return json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name}]}})
    with open(tr, "w") as fh:
        fh.write("\n".join([rec("Bash"), rec("Read"), json.dumps({"type": "user"}),
                            rec("mcp__dbhub-mpm__execute_sql")]) + "\n")
    tools, strong, off = scan_transcript(tr, 0)
    assert (tools, strong) == (3, True) and off == os.path.getsize(tr)
    with open(tr, "a") as fh:
        fh.write(rec("Bash") + "\n" + '{"type": "assistant", "partial')     # incomplete last line
    tools2, strong2, off2 = scan_transcript(tr, off)
    assert (tools2, strong2) == (1, False) and off2 < os.path.getsize(tr)

    trc = os.path.join(tmp, "c.jsonl")
    with open(trc, "w") as fh:
        fh.write(json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "exec_command"}}) + "\n")
        fh.write(json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "web_search"}}) + "\n")
    tools, strong, off = scan_transcript(trc, 0)
    assert (tools, strong) == (2, True) and off == os.path.getsize(trc)

    payload = {"session_id": "s1", "transcript_path": tr, "cwd": "/tmp"}
    assert cmd_check(payload, now=t0) == 0                     # first sighting only records state
    assert cmd_check(dict(payload, stop_hook_active=True), now=t0 + 9999) == 0
    with open(tr, "a") as fh:
        fh.write("\n" + "\n".join(rec("Bash") for _ in range(16)) + "\n")
    global SPAWN
    fired = []
    SPAWN = lambda p, n, s, codex: fired.append((n, s)) or True
    assert cmd_check(payload, now=t0 + MIN_INTERVAL_SECONDS + 5) == 0
    assert fired, "background writer should have been triggered"
    assert cmd_check(payload, now=t0 + MIN_INTERVAL_SECONDS + 10) == 0
    os.environ["WIKI_CAPTURE_ACTIVE"] = "1"
    try:
        before = len(fired)
        assert cmd_check(payload, now=t0 + 3 * MIN_INTERVAL_SECONDS) == 0   # recursion guard
        assert len(fired) == before
    finally:
        del os.environ["WIKI_CAPTURE_ACTIVE"]
    print("selftest OK")
    return 0


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "selftest":
        return selftest()
    try:
        payload = json.load(sys.stdin)
        if cmd == "check":
            return cmd_check(payload)
        if cmd == "autocommit":
            return cmd_autocommit(payload)
    except Exception as exc:                                   # never break session stop
        log_event("error", command=cmd, error=type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
