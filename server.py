#!/usr/bin/env python3
"""
agent-progress — read-only progress dashboard for Cline + opencode sessions.

Serves a small local web page (default http://127.0.0.1:8899) showing:
  * every session (Cline desktop + opencode): status, elapsed time,
    last tool call, latest assistant output, model, cost, tokens
  * team sub-task board (Cline teams.db) when present
  * a live feed of recent hook events (tool_call / tool_result / agent_start ...)

Data sources (opened read-only, never modified):
  Cline    : ~/.cline/data/db/sessions.db, ~/.cline/data/sessions/<id>/*.json,
             ~/.cline/data/logs/hooks.jsonl, ~/.cline/data/db/teams.db
  opencode : ~/.local/share/opencode/opencode.db  (session_v2, session_message)

Secrets files (secrets.json, providers.json, credential tables) are NOT read.

Endpoints:
  GET /                              -> index.html
  GET /api/state                     -> all sessions + teams + events (polled by UI)
  GET /api/session?source=&id=       -> one session with its message timeline

Run:  python3 server.py [--port 8899] [--host 127.0.0.1]
"""
import argparse
import json
import os
import re
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME = os.path.expanduser("~")
CLINE_DATA = os.environ.get("CLINE_DATA_DIR", os.path.join(HOME, ".cline", "data"))
CLINE_SESSIONS_DIR = os.path.join(CLINE_DATA, "sessions")
CLINE_DB = os.path.join(CLINE_DATA, "db", "sessions.db")
CLINE_TEAMS_DB = os.path.join(CLINE_DATA, "db", "teams.db")
CLINE_HOOKS = os.path.join(CLINE_DATA, "logs", "hooks.jsonl")
OPENCODE_DATA = os.environ.get("OPENCODE_DATA_DIR", os.path.join(HOME, ".local", "share", "opencode"))
OPENCODE_DB = os.path.join(OPENCODE_DATA, "opencode.db")
HERE = os.path.dirname(os.path.abspath(__file__))

MAX_CLINE_SESSIONS = 60
MAX_OPENCODE_SESSIONS = 40
HOOK_TAIL_BYTES = 2 * 1024 * 1024  # lines are large (full tool inputs), so read a bigger tail


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def now_ms():
    return int(time.time() * 1000)


def parse_iso_ms(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def ro_db(path):
    con = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=1.0)
    con.row_factory = sqlite3.Row
    return con


def clip(s, n=300):
    if s is None:
        return ""
    s = str(s).replace("\r", " ")
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def tool_detail(name, inp):
    """One-line human preview of a tool call input."""
    if inp is None:
        return ""
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except Exception:
            return clip(inp, 200)
    if not isinstance(inp, dict):
        return clip(str(inp), 200)
    for k in ("commands", "command", "file_path", "path", "pattern", "query", "url", "name"):
        v = inp.get(k)
        if v:
            if isinstance(v, (list, tuple)):
                v = v[0] if v else ""
            return clip(v, 200)
    return clip(json.dumps(inp, ensure_ascii=False), 200)


def clean_user_text(t):
    if not t:
        return ""
    t = str(t)
    if "<user-message>" in t:
        t = t.split("<user-message>")[-1].replace("</user-message>", "").strip()
    return t


# --------------------------------------------------------------------------- #
# title / outline derivation (no LLM: pulled out of the stored messages)
# --------------------------------------------------------------------------- #
USER_INPUT_TAG_RE = re.compile(r"</?user_input[^>]*>")
SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
BULLET_RE = re.compile(r"^\s{0,2}(?:[-*+•]|\d+[.)、])\s+(.*)$")
BOLD_LEAD_RE = re.compile(r"^(\*\*|__)[^*_]+(\*\*|__)")
OUTLINE_MAX = 5
OUTLINE_ITEM_LEN = 96
TITLE_LEN = 44


def strip_user_input(t):
    """Drop the <user_input ...> ... </user_input> wrapper Cline stores around prompts."""
    if not t:
        return ""
    return USER_INPUT_TAG_RE.sub("", str(t)).strip()


def clean_prompt(raw):
    """User prompt as readable text (no <user_input> wrapper, clipped)."""
    t = strip_user_input(raw or "")
    return clip(t, 800)


def progress_line(text):
    """One plain sentence for 'now doing' (falls back to '')."""
    line = sentence_summary(text or "", 1, 140)
    return line


def clean_md(s):
    """Flatten markdown emphasis / links / inline code into one plain line."""
    s = str(s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    return " ".join(s.split())


def _is_title_noise(line):
    """Lines that read badly as a title: URLs and bare file/directory paths."""
    s = line.strip()
    if not s:
        return True
    if SCHEME_RE.match(s):
        return True
    if re.match(r"^(?:/|~|\.\.?/)", s):
        return True
    if s.endswith("/") and "。" not in s and len(s) <= 60:
        return True
    return False


def derive_title(raw):
    """Concise title from a raw session prompt (Cline stores the first prompt as its title)."""
    t = strip_user_input(raw)
    if not t:
        return ""
    # subagent prompts are sometimes a JSON payload {"task": "..."} / {"prompt": "..."}
    if t.lstrip().startswith("{"):
        try:
            j = json.loads(t)
            if isinstance(j, dict):
                t = str(j.get("task") or j.get("prompt") or t)
        except Exception:
            pass
    first_line = ""
    for line in t.splitlines():
        s = line.strip()
        if not first_line and s:
            first_line = s
        if _is_title_noise(s):
            continue
        if s.startswith(("-", "*")) or s.startswith("CONTEXT") or s.startswith("You are a subagent"):
            continue
        m = re.match(r"^【(.+?)】\s*(.*)$", s)
        if m:
            label = re.sub(r"^\s*工作\s*\d+\s*[：:]\s*", "", m.group(1)).strip()
            if label:
                return clip(label, TITLE_LEN)
        flat = clean_md(s)
        # prefer the first sentence when it is already a short title-worthy phrase
        first_sentence = re.split(r"[。！？!?]", flat, maxsplit=1)[0].strip()
        if 2 <= len(first_sentence) <= TITLE_LEN:
            return first_sentence
        return clip(flat, TITLE_LEN)
    return clip(clean_md(first_line), TITLE_LEN)


def extract_outline(text, max_items=OUTLINE_MAX):
    """Build a short outline (headings / bold labels / bullets) from an assistant message."""
    if not text or not text.strip():
        return []
    items = []
    seen = set()
    paragraphs = []
    in_code = False

    def add(raw):
        item = clean_md(raw).strip().rstrip("：:").strip()
        item = clip(item, OUTLINE_ITEM_LEN)
        if len(item) < 2:
            return False
        key = item.lower()
        if key in seen:
            return False
        seen.add(key)
        items.append(item)
        return len(items) >= max_items

    for raw in text.splitlines():
        s = raw.rstrip()
        st = s.strip()
        if st.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code or not st:
            continue
        m = HEADING_RE.match(s)
        if m:
            if add(m.group(1)):
                return items
            continue
        if st.startswith("|"):
            continue  # markdown table row
        m = BULLET_RE.match(s)
        if m:
            if add(m.group(1)):
                return items
            continue
        if BOLD_LEAD_RE.match(st):
            if add(st):
                return items
            continue
        if len(paragraphs) < 2:
            paragraphs.append(st)

    if items:
        return items
    # no markdown structure at all -> first sentences of the message
    plain = " ".join(clean_md(x) for x in paragraphs) or clean_md(text)
    for part in re.split(r"(?<=[。！？!?；;])", plain):
        if add(part.strip()):
            break
    return items


# --------------------------------------------------------------------------- #
# Cline: messages summariser (cached by mtime/size)
# --------------------------------------------------------------------------- #
_summary_lock = threading.Lock()
_summary_cache = {}  # path -> ((mtime_ns, size), summary)


def summarize_cline_messages(path):
    """Return {tool_count, last_tool, last_text, message_count, last_ts}."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    with _summary_lock:
        hit = _summary_cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
    except Exception:
        return None
    msgs = doc.get("messages") if isinstance(doc, dict) else None
    if not isinstance(msgs, list):
        msgs = []

    tool_count = 0
    last_tool = None
    last_text = ""
    last_assistant_ts = None
    first_user_text = ""
    last_ts = None
    for m in msgs:
        if not isinstance(m, dict):
            continue
        ts = m.get("ts")
        if ts:
            last_ts = ts
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, str):
            if role == "assistant" and content.strip():
                last_text = content
                last_assistant_ts = ts
            elif role == "user" and content.strip() and not first_user_text:
                first_user_text = content
            continue
        if not isinstance(content, list):
            continue
        parts_text = []
        for p in content:
            if not isinstance(p, dict):
                continue
            t = p.get("type")
            if t == "tool_use":
                tool_count += 1
                last_tool = {
                    "name": p.get("name"),
                    "detail": tool_detail(p.get("name"), p.get("input")),
                    "ts": ts,
                }
            elif t == "text" and p.get("text"):
                if role == "assistant":
                    parts_text.append(p["text"])
                elif role == "user" and not first_user_text:
                    first_user_text = p["text"]
        if role == "assistant" and parts_text:
            last_text = "\n".join(parts_text)
            last_assistant_ts = ts

    summary = {
        "tool_count": tool_count,
        "last_tool": last_tool,
        "last_text": clip(last_text, 600),
        "last_assistant_ts": last_assistant_ts,
        "outline": extract_outline(last_text),
        "first_user_text": clean_user_text(first_user_text),
        "message_count": len(msgs),
        "last_ts": last_ts,
    }
    with _summary_lock:
        _summary_cache[path] = (key, summary)
    return summary


# --------------------------------------------------------------------------- #
# Cline: sessions (sqlite + messages json)
# --------------------------------------------------------------------------- #
CLINE_STATUS_MAP = {
    "running": "running",
    "completed": "done",
    "failed": "failed",
    "cancelled": "cancelled",
    "idle": "idle",
}


def cline_sessions(limit=MAX_CLINE_SESSIONS):
    out = []
    if not os.path.exists(CLINE_DB):
        return out
    try:
        con = ro_db(CLINE_DB)
        rows = con.execute(
            "select session_id, source, pid, started_at, ended_at, exit_code, status, provider, model, "
            "cwd, workspace_root, team_name, parent_session_id, parent_agent_id, agent_id, is_subagent, "
            "prompt, metadata_json, messages_path, updated_at "
            "from sessions order by updated_at desc limit ?",
            (limit,),
        ).fetchall()
        con.close()
    except Exception as e:  # noqa: BLE001 - never let a data source take the page down
        return [{"source": "cline", "error": str(e)}]

    for r in rows:
        sid = r["session_id"]
        try:
            meta = json.loads(r["metadata_json"] or "{}")
        except Exception:
            meta = {}
        mpath = r["messages_path"] or os.path.join(CLINE_SESSIONS_DIR, sid, sid + ".messages.json")
        summ = summarize_cline_messages(mpath) or {}
        usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}

        started = parse_iso_ms(r["started_at"])
        updated = parse_iso_ms(r["updated_at"])
        ended = parse_iso_ms(r["ended_at"])
        last_ts = summ.get("last_ts")
        last_activity = max([t for t in (updated, last_ts, started) if t] or [0]) or None

        title = (
            derive_title(r["prompt"])
            or derive_title(summ.get("first_user_text") or "")
            or clip(meta.get("title") or "", 120)
            or sid
        )
        status = CLINE_STATUS_MAP.get(r["status"], r["status"] or "unknown")

        out.append(
            {
                "source": "cline",
                "id": sid,
                "title": clip(title, 120),
                "prompt": clean_prompt(r["prompt"]) or clip(clean_prompt(summ.get("first_user_text") or ""), 800),
                "status": status,
                "started_at": started,
                "updated_at": updated,
                "ended_at": ended,
                "last_activity": last_activity,
                "cwd": r["cwd"],
                "model": r["model"],
                "provider": r["provider"],
                "team_name": r["team_name"],
                "agent_id": r["agent_id"],
                "parent_session_id": r["parent_session_id"],
                "is_subagent": bool(r["is_subagent"]),
                "cost": meta.get("totalCost") if meta.get("totalCost") is not None else usage.get("totalCost"),
                "tokens_in": usage.get("inputTokens"),
                "tokens_out": usage.get("outputTokens"),
                "tool_count": summ.get("tool_count", 0),
                "last_tool": summ.get("last_tool"),
                "last_text": summ.get("last_text") or "",
                "progress_text": progress_line(summ.get("last_text") or ""),
                "progress_ts": summ.get("last_assistant_ts"),
                "outline": summ.get("outline") or [],
                "message_count": summ.get("message_count", 0),
            }
        )

    out.sort(key=lambda s: s.get("last_activity") or 0, reverse=True)
    return out


# --------------------------------------------------------------------------- #
# opencode: sessions (sqlite: session_v2 + session_message)
# --------------------------------------------------------------------------- #
def _opencode_last_messages(con, sid, n=12):
    try:
        return con.execute(
            "select type, data, seq, time_created from session_message "
            "where session_id=? order by seq desc limit ?",
            (sid, n),
        ).fetchall()
    except Exception:
        return []


def opencode_sessions(limit=MAX_OPENCODE_SESSIONS):
    out = []
    if not os.path.exists(OPENCODE_DB):
        return out
    try:
        con = ro_db(OPENCODE_DB)
        rows = con.execute(
            "select id, title, directory, parent_id, time_created, time_updated, time_idle, "
            "idle_outcome, cost, tokens_input, tokens_output, model "
            "from session_v2 order by time_updated desc limit ?",
            (limit,),
        ).fetchall()
        for r in rows:
            msgs = _opencode_last_messages(con, r["id"], 24)
            last_type = msgs[0]["type"] if msgs else None
            last_text = ""
            assistant_text = ""
            last_user_text = ""
            last_tool = None
            for m in msgs:
                try:
                    j = json.loads(m["data"] or "{}")
                except Exception:
                    continue
                if m["type"] == "assistant":
                    for item in j.get("content") or []:
                        if not isinstance(item, dict):
                            continue
                        if item.get("type") == "tool" and last_tool is None:
                            inp = (item.get("state") or {}).get("input") or {}
                            last_tool = {
                                "name": item.get("name"),
                                "detail": tool_detail(item.get("name"), inp),
                                "ts": m["time_created"],
                            }
                        elif item.get("type") == "text" and not assistant_text:
                            assistant_text = item.get("text") or ""
                            last_text = assistant_text
                elif m["type"] == "user" and not last_user_text:
                    last_user_text = clean_user_text(j.get("text") or "")
            # prefer the latest assistant reply; fall back to the user's own message
            if not last_text:
                last_text = last_user_text

            model = r["model"]
            try:
                mj = json.loads(model or "{}")
                model = mj.get("id") or model
            except Exception:
                pass

            if last_type == "idle":
                outcome = r["idle_outcome"]
                if outcome == "succeeded":
                    status = "done"
                elif outcome == "interrupted":
                    status = "cancelled"
                else:
                    status = "idle"
            elif last_type in ("user", "assistant", "synthetic"):
                status = "running"
            elif last_type is None:
                status = "idle"
            else:
                status = last_type

            out.append(
                {
                    "source": "opencode",
                    "id": r["id"],
                    "title": clip(r["title"] or "(無標題)", 120),
                    "prompt": clip(clean_prompt(last_user_text) or clean_prompt(r["title"] or ""), 800),
                    "status": status,
                    "started_at": r["time_created"],
                    "updated_at": r["time_updated"],
                    "ended_at": r["time_idle"],
                    "last_activity": r["time_updated"],
                    "cwd": r["directory"],
                    "model": model,
                    "provider": "opencode",
                    "team_name": None,
                    "agent_id": None,
                    "parent_session_id": r["parent_id"],
                    "is_subagent": bool(r["parent_id"]),
                    "cost": r["cost"],
                    "tokens_in": r["tokens_input"],
                    "tokens_out": r["tokens_output"],
                    "tool_count": None,
                    "last_tool": last_tool,
                    "last_text": clip(last_text, 600),
                    "progress_text": progress_line(assistant_text),
                    "progress_ts": r["time_updated"],
                    "outline": extract_outline(last_text),
                    "message_count": None,
                }
            )
        con.close()
    except Exception as e:  # noqa: BLE001
        return [{"source": "opencode", "error": str(e)}]

    out.sort(key=lambda s: s.get("last_activity") or 0, reverse=True)
    return out


# --------------------------------------------------------------------------- #
# Tasks: one card per user-level task = root session + its sub-sessions
# --------------------------------------------------------------------------- #
SUMMARY_SENTENCES = 2
SUMMARY_LEN = 260


def sentence_summary(text, n=SUMMARY_SENTENCES, limit=SUMMARY_LEN):
    """First one or two plain sentences of an assistant message."""
    t = clean_md(text or "")
    if not t:
        return ""
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?])", t) if p.strip()]
    return clip(" ".join(parts[:n]).strip(), limit)


def _task_status(root, group):
    """A task is running if anything under it runs; otherwise follow the root."""
    if any(s.get("status") == "running" for s in group):
        return "running"
    st = root.get("status") or "idle"
    if st in ("failed", "cancelled", "done"):
        return st
    if any(s.get("status") == "failed" for s in group):
        return "failed"
    return st


def build_tasks(sessions):
    """Fold sessions into tasks: one per root session, its sub-sessions folded in."""
    by_id = {}
    for s in sessions:
        sid = s.get("id")
        if sid:
            by_id.setdefault(sid, s)

    children = {}
    roots = []
    for s in sessions:
        pid = s.get("parent_session_id")
        parent = by_id.get(pid) if pid else None
        if parent is not None and parent is not s and parent.get("source") == s.get("source"):
            children.setdefault(pid, []).append(s)
        elif s.get("is_subagent") and pid:
            continue  # parent scrolled out of the window; don't show sub-work as a task
        else:
            roots.append(s)

    tasks = []
    for r in roots:
        kids = sorted(children.get(r.get("id"), []), key=lambda x: x.get("last_activity") or 0)
        group = [r] + kids

        starts = [x["started_at"] for x in group if x.get("started_at")]
        updates = [x["last_activity"] for x in group if x.get("last_activity")]
        started_at = min(starts) if starts else None
        last_activity = max(updates) if updates else None
        elapsed = (last_activity - started_at) if (started_at and last_activity) else None

        costs = [x["cost"] for x in group if isinstance(x.get("cost"), (int, float))]
        t_in = [x["tokens_in"] for x in group if x.get("tokens_in") is not None]
        t_out = [x["tokens_out"] for x in group if x.get("tokens_out") is not None]
        tools = [x["tool_count"] for x in group if x.get("tool_count") is not None]

        bullets = [b for b in (r.get("outline") or []) if b]
        if not bullets and kids:
            for k in kids:
                kb = [b for b in (k.get("outline") or []) if b]
                if kb:
                    bullets.append(clip(k.get("title") or "子工作", 40) + "：" + kb[0])
                if len(bullets) >= OUTLINE_MAX:
                    break
        summary = sentence_summary(r.get("last_text") or "")
        if not bullets and not summary and kids:
            done = [k.get("title") for k in kids if k.get("status") == "done"]
            if done:
                summary = f"子工作完成 {len(done)}/{len(kids)}：" + "、".join(clip(x or "", 30) for x in done)

        subtasks = []
        for k in kids:
            kb = [b for b in (k.get("outline") or []) if b][:2]
            if not kb:
                ks = sentence_summary(k.get("last_text") or "", 1, 160)
                if ks:
                    kb = [ks]
            subtasks.append(
                {
                    "id": k.get("id"),
                    "source": k.get("source"),
                    "title": k.get("title") or "",
                    "status": k.get("status"),
                    "last_activity": k.get("last_activity"),
                    "result": kb,
                }
            )

        status = _task_status(r, group)

        # plain-language "now doing": newest assistant sentence among the group
        progress = ""
        prog_ts = 0
        for x in group:
            pt = x.get("progress_text") or ""
            pts = x.get("progress_ts") or 0
            if pt and pts >= prog_ts:
                progress = pt
                prog_ts = pts
        if not progress:
            progress = sentence_summary(r.get("last_text") or "", 1, 140)

        tasks.append(
            {
                "id": r.get("id"),
                "source": r.get("source"),
                "title": r.get("title") or "(無任務名稱)",
                "prompt": r.get("prompt") or "",
                "status": status,
                "progress": progress,
                "started_at": started_at,
                "last_activity": last_activity,
                "elapsed_ms": elapsed,
                "model": r.get("model"),
                "cwd": r.get("cwd"),
                "cost": round(sum(costs), 6) if costs else None,
                "tokens_in": sum(t_in) if t_in else None,
                "tokens_out": sum(t_out) if t_out else None,
                "tool_count": sum(tools) if tools else None,
                "session_count": len(group),
                "subtasks": subtasks,
                "result": {"summary": summary, "bullets": bullets},
            }
        )

    tasks.sort(key=lambda t: t.get("last_activity") or 0, reverse=True)
    return tasks


# --------------------------------------------------------------------------- #
# Cline: team board (teams.db)
# --------------------------------------------------------------------------- #
def cline_teams():
    teams = {}
    if not os.path.exists(CLINE_TEAMS_DB):
        return []
    try:
        con = ro_db(CLINE_TEAMS_DB)
        try:
            for r in con.execute(
                "select team_name, task_id, title, status, assignee, summary, updated_at "
                "from team_tasks order by updated_at desc limit 200"
            ):
                t = teams.setdefault(r["team_name"], {"team_name": r["team_name"], "tasks": [], "runs": []})
                t["tasks"].append(
                    {
                        "task_id": r["task_id"],
                        "title": clip(r["title"], 140),
                        "status": r["status"],
                        "assignee": r["assignee"],
                        "summary": clip(r["summary"] or "", 400),
                        "updated_at": parse_iso_ms(r["updated_at"]),
                    }
                )
        except Exception:
            pass
        try:
            for r in con.execute(
                "select team_name, run_id, agent_id, task_id, status, message, started_at, ended_at, heartbeat_at "
                "from team_runs order by started_at desc limit 200"
            ):
                t = teams.setdefault(r["team_name"], {"team_name": r["team_name"], "tasks": [], "runs": []})
                t["runs"].append(
                    {
                        "run_id": r["run_id"],
                        "agent_id": r["agent_id"],
                        "task_id": r["task_id"],
                        "status": r["status"],
                        "message": clip(r["message"] or "", 200),
                        "started_at": parse_iso_ms(r["started_at"]),
                        "ended_at": parse_iso_ms(r["ended_at"]),
                        "heartbeat_at": parse_iso_ms(r["heartbeat_at"]),
                    }
                )
        except Exception:
            pass
        con.close()
    except Exception:
        pass
    return list(teams.values())


# --------------------------------------------------------------------------- #
# Cline: recent hook events (tail hooks.jsonl incrementally)
# --------------------------------------------------------------------------- #
class HookTail:
    """Incrementally read the tail of hooks.jsonl (append-only JSONL)."""

    def __init__(self, path, maxlen=400):
        self.path = path
        self.events = deque(maxlen=maxlen)
        self.offset = None
        self.inode = None
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            try:
                st = os.stat(self.path)
            except OSError:
                return list(self.events)
            if self.offset is None or self.inode != st.st_ino or st.st_size < self.offset:
                self.offset = max(0, st.st_size - HOOK_TAIL_BYTES)
                self.inode = st.st_ino
            try:
                with open(self.path, "rb") as f:
                    f.seek(self.offset)
                    data = f.read()
            except OSError:
                return list(self.events)
            self.offset += len(data)
            for line in data.split(b"\n"):
                line = line.strip()
                if not line:
                    continue
                try:
                    self.events.append(parse_hook_event(json.loads(line)))
                except Exception:
                    continue  # partial first line / malformed line
            return list(self.events)


def parse_hook_event(d):
    hook = d.get("hookName") or ""
    ctx = d.get("sessionContext") if isinstance(d.get("sessionContext"), dict) else {}
    ev = {
        "source": "cline",
        "ts": parse_iso_ms(d.get("ts") or d.get("timestamp")),
        "hook": hook,
        "session": ctx.get("rootSessionId") or d.get("sessionId") or d.get("taskId"),
        "agent": d.get("agent_id"),
        "tool": None,
        "text": "",
    }
    if hook == "tool_call":
        tc = d.get("tool_call") or {}
        ev["tool"] = tc.get("name")
        ev["text"] = tool_detail(tc.get("name"), tc.get("input"))
    elif hook == "tool_result":
        tr = d.get("tool_result") or {}
        ev["tool"] = tr.get("name")
        ev["text"] = tool_detail(tr.get("name"), tr.get("input"))
    elif hook == "agent_end":
        turn = d.get("turn") if isinstance(d.get("turn"), dict) else {}
        ev["text"] = clip(turn.get("outputText") or "", 240)
    elif hook == "prompt_submit":
        ev["text"] = "prompt submitted"
    elif hook == "agent_abort":
        ev["text"] = "aborted"
    elif hook == "agent_error":
        ev["text"] = clip(str(d.get("error") or d.get("message") or "error"), 200)
    elif hook == "session_shutdown":
        ev["text"] = str(d.get("reason") or "shutdown")
    elif hook == "agent_start":
        ev["text"] = "start"
    return ev


HOOKS = HookTail(CLINE_HOOKS)


# --------------------------------------------------------------------------- #
# Session detail (timeline of messages)
# --------------------------------------------------------------------------- #
MAX_TIMELINE = 60


def _tool_result_preview(p):
    val = p.get("content")
    if val is None:
        val = p.get("result")
    if val is None:
        val = p.get("output")
    if isinstance(val, list):
        chunks = []
        for c in val:
            if isinstance(c, dict) and c.get("type") == "text":
                chunks.append(c.get("text") or "")
            else:
                chunks.append(str(c))
        val = "\n".join(chunks)
    return clip(val or "", 240)


def cline_session_detail(sid):
    if not os.path.exists(CLINE_DB):
        return None
    try:
        con = ro_db(CLINE_DB)
        row = con.execute("select session_id, messages_path from sessions where session_id=?", (sid,)).fetchone()
        con.close()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    if row is None:
        return None
    mpath = row["messages_path"] or os.path.join(CLINE_SESSIONS_DIR, sid, sid + ".messages.json")
    try:
        with open(mpath, "r", encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    timeline = []
    for m in (doc.get("messages") or [])[-MAX_TIMELINE:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role") or "?"
        content = m.get("content")
        item = {"role": role, "ts": m.get("ts"), "text": "", "tools": []}
        if isinstance(content, str):
            item["text"] = clip(content, 1500)
        elif isinstance(content, list):
            texts = []
            for p in content:
                if not isinstance(p, dict):
                    continue
                t = p.get("type")
                if t == "text" and p.get("text"):
                    texts.append(p["text"])
                elif t == "tool_use":
                    item["tools"].append(
                        {"kind": "call", "name": p.get("name"), "detail": tool_detail(p.get("name"), p.get("input"))}
                    )
                elif t == "tool_result":
                    item["tools"].append({"kind": "result", "name": p.get("name") or "", "detail": _tool_result_preview(p)})
            item["text"] = clip("\n".join(texts), 1500)
        timeline.append(item)
    return {"source": "cline", "id": sid, "timeline": timeline}


def opencode_session_detail(sid):
    if not os.path.exists(OPENCODE_DB):
        return None
    try:
        con = ro_db(OPENCODE_DB)
        row = con.execute("select id, title from session_v2 where id=?", (sid,)).fetchone()
        if row is None:
            con.close()
            return None
        msgs = con.execute(
            "select type, data, seq, time_created from session_message "
            "where session_id=? order by seq desc limit ?",
            (sid, MAX_TIMELINE),
        ).fetchall()
        con.close()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    timeline = []
    for m in reversed(msgs):
        try:
            j = json.loads(m["data"] or "{}")
        except Exception:
            continue
        item = {"role": m["type"], "ts": m["time_created"], "text": "", "tools": []}
        if m["type"] == "assistant":
            texts = []
            for p in j.get("content") or []:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text" and p.get("text"):
                    texts.append(p["text"])
                elif p.get("type") == "tool":
                    st = p.get("state") or {}
                    item["tools"].append(
                        {
                            "kind": "call",
                            "name": p.get("name"),
                            "detail": tool_detail(p.get("name"), st.get("input")),
                        }
                    )
            item["text"] = clip("\n".join(texts), 1500)
        elif m["type"] == "user":
            item["text"] = clip(clean_user_text(j.get("text") or ""), 1500)
        elif m["type"] == "idle":
            item["text"] = "idle: " + str(j.get("outcome") or "")
        timeline.append(item)
    return {"source": "opencode", "id": sid, "timeline": timeline}


# --------------------------------------------------------------------------- #
# Combined state
# --------------------------------------------------------------------------- #
def build_state():
    cline = cline_sessions()
    oc = opencode_sessions()
    errs = [s for s in (cline + oc) if isinstance(s, dict) and "error" in s]
    sessions = [s for s in (cline + oc) if isinstance(s, dict) and "error" not in s]
    for s in sessions:
        s.setdefault("source", "cline")
    sessions.sort(key=lambda s: s.get("last_activity") or 0, reverse=True)

    tasks = build_tasks(sessions)

    events = sorted(HOOKS.read(), key=lambda e: e.get("ts") or 0, reverse=True)[:120]

    counts = {
        "total": len(sessions),
        "running": sum(1 for s in sessions if s.get("status") == "running"),
        "cline": sum(1 for s in sessions if s.get("source") == "cline"),
        "opencode": sum(1 for s in sessions if s.get("source") == "opencode"),
        "tasks": len(tasks),
        "tasks_running": sum(1 for t in tasks if t.get("status") == "running"),
    }
    return {
        "generated_at": now_ms(),
        "counts": counts,
        "tasks": tasks,
        "sessions": sessions,
        "teams": cline_teams(),
        "events": events,
        "errors": errs,
    }


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "agent-progress/1.0"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        return

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif u.path == "/api/state":
                self._json(build_state())
            elif u.path == "/api/session":
                qs = parse_qs(u.query)
                source = (qs.get("source") or [""])[0]
                sid = (qs.get("id") or [""])[0]
                if not sid:
                    self._json({"error": "missing id"}, 400)
                    return
                detail = cline_session_detail(sid) if source == "cline" else opencode_session_detail(sid)
                if detail is None:
                    self._json({"error": "session not found", "source": source, "id": sid}, 404)
                else:
                    self._json(detail)
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as e:  # noqa: BLE001
            self._json({"error": str(e)}, 500)


def main():
    ap = argparse.ArgumentParser(description="agent-progress dashboard")
    ap.add_argument("--host", default=os.environ.get("AGENT_PROGRESS_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("AGENT_PROGRESS_PORT", "8899")))
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"agent-progress dashboard: http://{args.host}:{args.port}")
    print(f"  cline data    : {CLINE_DATA}")
    print(f"  opencode db   : {OPENCODE_DB}")
    print("  Ctrl-C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()





