"""agentos dashboard backend — routes mount under /api/plugins/agentos/.

Runs inside the gateway process. Dependency-light: fastapi + stdlib + PyYAML.
Heavy/fragile integrations (webull, plaid) run as subprocesses in their own
venv under ~/.hermes/agentos/venv and write JSON snapshots to the cache dir.
"""
from __future__ import annotations

import base64
import csv
import datetime as _dt
import difflib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml
from fastapi import APIRouter, Body, HTTPException, Response
from fastapi.responses import StreamingResponse

router = APIRouter()

HOME = Path.home()
AGENTOS = HOME / ".hermes" / "agentos"
CACHE = AGENTOS / "cache"
GOALS_FILE = AGENTOS / "goals.md"
APPS_FILE = AGENTOS / "apps.yaml"
ENV_FILE = AGENTOS / ".env"
MONEY_VENV_PY = AGENTOS / "venv" / "Scripts" / "python.exe"
if not MONEY_VENV_PY.exists():
    MONEY_VENV_PY = AGENTOS / "venv" / "bin" / "python"

AGENTOS_YAML = AGENTOS / "agentos.yaml"


def _agentos_config() -> dict:
    """Optional instance config: persona, hub url, db target, tz, service pings.

    Lives outside the repo (~/.hermes/agentos/agentos.yaml) so a public checkout
    carries no personal topology. Every key has a generic default.
    """
    if not AGENTOS_YAML.exists():
        return {}
    try:
        data = yaml.safe_load(AGENTOS_YAML.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except yaml.YAMLError:
        return {}


_CFG = _agentos_config()
_PERSONA = str(_CFG.get("persona") or "the operator")
_HUB_URL = str(_CFG.get("hub_url") or "http://localhost:3003")
_DB_CFG = _CFG.get("db") if isinstance(_CFG.get("db"), dict) else {}
AGENTOS_TZ = _dt.timezone(_dt.timedelta(hours=float(_CFG.get("tz_offset_hours", -7))))

# ---------------------------------------------------------------- helpers


# Windows: never let child processes (gws.cmd, ssh, hermes chat, shell one-liners)
# pop a visible console window over the user's desktop. CREATE_NEW_CONSOLE sites
# (webull login) are deliberately excluded — they need user interaction.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _sh(args: list[str], timeout: int = 30, env: dict | None = None) -> tuple[int, str, str]:
    # Strip PYTHONPATH/PYTHONHOME: a stray PYTHONPATH pointing at a foreign
    # site-packages (e.g. a hermes installs venv) shadows the agentos venv's
    # own packages — a broken numpy there made webull imports fail.
    if env is None:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env,
                           creationflags=_NO_WINDOW)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", str(e)


def _local_date() -> str:
    return _dt.datetime.now(AGENTOS_TZ).strftime("%Y-%m-%d")


def _read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


# ---------------------------------------------------------------- health


@router.get("/health")
def health():
    return {"ok": True, "date": _local_date(), "time": _dt.datetime.now().isoformat(timespec="seconds")}


# ---------------------------------------------------------------- metrics


def _psql(sql: str, timeout: int = 25) -> list[list[str]]:
    # SQL goes over ssh stdin, output as CSV — nothing shell-special in the
    # remote command line or the payload.
    args = [
        _ssh_bin(), str(_DB_CFG.get("ssh_host", "db-host")),
        "psql", "-U", str(_DB_CFG.get("psql_user", "postgres")),
        "-d", str(_DB_CFG.get("psql_db", "postgres")),
        "-t", "--csv",
    ]
    try:
        p = subprocess.run(args, input=sql, capture_output=True, text=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"timeout after {timeout}s"
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"psql failed: {err.strip()[:300]}")
    rows = list(csv.reader(out.strip().splitlines()))
    return [r for r in rows if any(cell.strip() for cell in r)]


METRICS_SQL = """
SELECT
  (SELECT count(*) FROM leads WHERE created_at >= date_trunc('week', now()) AND deleted_at IS NULL) AS leads_week,
  (SELECT count(*) FROM jobs WHERE created_at >= date_trunc('week', now()) AND deleted_at IS NULL) AS jobs_week,
  (SELECT COALESCE(SUM(amount_paid), 0) FROM jobs WHERE deleted_at IS NULL AND created_at >= date_trunc('month', now())) AS revenue_mtd,
  (SELECT count(*) FROM jobs WHERE scheduled_date = current_date AND deleted_at IS NULL) AS jobs_today;
"""

STATUS_SQL = (
    "SELECT status, count(*), COALESCE(SUM(total_price), 0) FROM jobs "
    "WHERE deleted_at IS NULL GROUP BY status ORDER BY count(*) DESC;"
)

# Daily collected revenue for the last 30 days (deck ribbon sparkline).
# Day boundaries are Phoenix-local to match how D reads the business.
REVENUE_SERIES_SQL = """
SELECT to_char(d.day, 'YYYY-MM-DD') AS day, COALESCE(SUM(j.amount_paid), 0) AS revenue
FROM generate_series(current_date - 29, current_date, interval '1 day') AS d(day)
LEFT JOIN jobs j
  ON (j.created_at AT TIME ZONE 'America/Phoenix')::date = d.day::date
 AND j.deleted_at IS NULL
GROUP BY d.day ORDER BY d.day;
"""


@router.get("/metrics")
def metrics():
    hdr = _psql(METRICS_SQL)[0]
    cols = ["leads_week", "jobs_week", "revenue_mtd", "jobs_today"]
    data = dict(zip(cols, hdr))
    by_status = [{"status": r[0], "count": int(r[1]), "total_price": float(r[2])} for r in _psql(STATUS_SQL)]
    try:
        rev_rows = _psql(REVENUE_SERIES_SQL)
        revenue_series = [float(r[1]) for r in rev_rows]
        revenue_series_dates = [r[0] for r in rev_rows]
    except HTTPException:
        revenue_series, revenue_series_dates = [], []  # sparkline is best-effort
    return {"date": _local_date(), **data, "revenue_mtd": float(data["revenue_mtd"]),
            "jobs_by_status": by_status,
            "revenue_series": revenue_series, "revenue_series_dates": revenue_series_dates}


# This week's individual leads — the metrics card counts them, this names them.
LEADS_SQL = """
SELECT id, name, COALESCE(phone, ''), COALESCE(email, ''), COALESCE(source, ''), status,
       COALESCE(estimated_value, 0),
       to_char(created_at AT TIME ZONE 'America/Phoenix', 'Dy DD Mon HH12:MI')
FROM leads
WHERE created_at >= date_trunc('week', now()) AND deleted_at IS NULL
ORDER BY created_at DESC;
"""


@router.get("/metrics/leads")
def metrics_leads():
    rows = _psql(LEADS_SQL)
    leads = [{"id": int(r[0]), "name": r[1], "phone": r[2], "email": r[3],
              "source": r[4], "status": r[5], "value": float(r[6]), "created": r[7]}
             for r in rows]
    return {"date": _local_date(), "count": len(leads), "leads": leads}


# ---------------------------------------------------------------- calendar & mail (gws CLI)


def _gws_accounts() -> list[dict]:
    """gws account profiles — default config + any extra config dirs.

    Override via agentos.yaml `gws.accounts: [{name, config_dir}]`. Each extra
    account needs GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file (key lives in its
    config dir) — set up with `gws auth login` against that config dir.
    """
    cfg = _CFG.get("gws") if isinstance(_CFG.get("gws"), dict) else {}
    out = []
    for a in (cfg.get("accounts") or [{"name": "personal", "config_dir": ""},
                                      {"name": "business", "config_dir": ""}]):
        if not isinstance(a, dict) or not a.get("name"):
            continue
        out.append({"name": str(a["name"]), "config_dir": str(a.get("config_dir") or "")})
    return out


def _gws_path() -> str:
    return shutil.which("gws") or str(HOME / "AppData" / "Roaming" / "npm" / "gws.cmd")


def _gws_run(args: list[str], config_dir: str, timeout: int = 60) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    if config_dir:
        # Windows-native path required — a POSIX-style path reaches the node
        # CLI unresolved and fails with "No OAuth client configured".
        env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = os.path.normpath(config_dir)
        env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    return _sh([_gws_path()] + args, timeout=timeout, env=env)


def _json_tail(out: str):
    """gws prints a 'Using keyring backend:' banner before the JSON body."""
    if not out:
        return None
    idx = out.find("{")
    if idx < 0:
        idx = out.find("[")
    if idx < 0:
        return None
    try:
        return json.loads(out[idx:])
    except json.JSONDecodeError:
        return None


def _cached_json(name: str, ttl: int, refetch):
    """Disk-cached fetch — stale copy survives backend restarts and gws hiccups."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / name
    now = time.time()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if now - data.get("ts", 0) < ttl:
            return data
    except (json.JSONDecodeError, OSError):
        data = None
    fresh = refetch()
    if fresh is not None:
        fresh["ts"] = now
        path.write_text(json.dumps(fresh), encoding="utf-8")
        return fresh
    if data is not None:
        data["stale"] = True
        return data
    return {"ts": 0, "stale": True, "accounts": []}


def _parse_agenda(raw) -> list[dict]:
    """Normalize `gws calendar +agenda` JSON — shape varies by version."""
    if isinstance(raw, dict):
        raw = raw.get("events") or raw.get("items") or raw.get("days") or []
    if not isinstance(raw, list):
        return []
    out = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        start = e.get("start")
        end = e.get("end")
        # +agenda events: flat ISO strings; raw API events: nested {dateTime,date}
        if isinstance(start, dict):
            when = start.get("dateTime") or start.get("date") or ""
            all_day = "dateTime" not in start
            end_s = end.get("dateTime") or end.get("date") or "" if isinstance(end, dict) else ""
        else:
            when = str(start or "")
            all_day = "T" not in when
            end_s = str(end or "") if end else ""
        out.append({
            "when": when,
            "all_day": all_day,
            "end": end_s,
            "summary": e.get("summary") or e.get("title") or "(untitled)",
            "calendar": e.get("calendar") or e.get("calendarName") or e.get("calendar_name") or "",
            "location": e.get("location") or "",
        })
    return out


def _parse_triage(raw) -> list[dict]:
    """Normalize `gws gmail +triage` JSON — sender/subject/date per help text."""
    if isinstance(raw, dict):
        raw = raw.get("messages") or raw.get("items") or raw.get("emails") or []
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        sender = m.get("sender") or m.get("from") or ""
        if "<" in sender and sender.endswith(">"):
            sender = sender.split("<", 1)[0].strip() or sender
        out.append({
            "from": sender,
            "subject": m.get("subject") or "(no subject)",
            "date": m.get("date") or m.get("internalDate") or "",
            "snippet": (m.get("snippet") or "")[:160],
            "id": str(m.get("id") or m.get("messageId") or ""),
        })
    return out


def _fetch_calendar_account(config_dir: str) -> tuple[bool, str, list[dict]]:
    """All calendars for one account, now → +2 days.

    Uses raw events.list per calendar — the `+agenda` helper's day window is
    shifted +1 (timeMin lands on tomorrow), which silently drops today.
    """
    rc, out, err = _gws_run(["calendar", "calendarList", "list", "--format", "json"], config_dir)
    body = _json_tail(out) if rc == 0 else None
    cals = (body or {}).get("items", []) if isinstance(body, dict) else []
    if not cals:
        return rc == 0, (err or out)[:160], []
    now = _dt.datetime.now(AGENTOS_TZ)
    tmin = now.isoformat(timespec="seconds")
    tmax = (now + _dt.timedelta(days=2)).isoformat(timespec="seconds")
    rows: list[dict] = []
    last_err = ""
    for cal in cals:
        cid = str(cal.get("id") or "")
        if not cid:
            continue
        params = {"calendarId": cid, "timeMin": tmin, "timeMax": tmax,
                  "singleEvents": True, "orderBy": "startTime", "maxResults": 20}
        rc2, out2, err2 = _gws_run(["calendar", "events", "list", "--format", "json",
                                    "--params", json.dumps(params)], config_dir)
        if rc2 != 0:
            last_err = (err2 or out2)[:160]
            continue
        body2 = _json_tail(out2)
        for e in ((body2 or {}).get("items") or []) if isinstance(body2, dict) else []:
            parsed = _parse_agenda([e])
            if parsed:
                row = parsed[0]
                row["id"] = str(e.get("id") or "")
                row["calendar"] = str(cal.get("summary") or cid)
                rows.append(row)
    return True, last_err, rows


def _fetch_gws_pair(kind: str) -> dict:
    """One read per account: calendar agenda / unread-mail triage."""
    accounts = []
    for a in _gws_accounts():
        if kind == "calendar":
            ok, err, rows = _fetch_calendar_account(a["config_dir"])
        else:
            rc, out, err = _gws_run(["gmail", "+triage", "--max", "12", "--format", "json"], a["config_dir"])
            ok, err, rows = rc == 0, (err or out)[:160], _parse_triage(_json_tail(out) if rc == 0 else None)
        accounts.append({"name": a["name"], "ok": ok, "error": err if not ok else "",
                         "items": rows})
    return {"date": _local_date(), "accounts": accounts}


@router.get("/calendar/agenda")
def calendar_agenda():
    return _cached_json("gws-agenda.json", ttl=300, refetch=lambda: _fetch_gws_pair("calendar"))


@router.get("/mail/inbox")
def mail_inbox():
    return _cached_json("gws-mail.json", ttl=180, refetch=lambda: _fetch_gws_pair("mail"))


@router.post("/calendar/add")
def calendar_add(body: dict = Body(...)):
    """Create a calendar event on one account's primary calendar, then verify
    by reading it back. Body: {account, title, start (ISO or HH:MM today/tomorrow),
    duration_min}. Returns the created event + verification."""
    account = str(body.get("account") or "").strip().lower()
    title = str(body.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")
    duration = int(body.get("duration_min") or 45)
    accounts = _gws_accounts()
    target = next((a for a in accounts if a["name"].lower() == account), None)
    if target is None:
        raise HTTPException(status_code=400, detail=f"unknown account '{account}' — have: {[a['name'] for a in accounts]}")

    # start: full ISO from the UI, or HH:MM interpreted on today/tomorrow local
    start_raw = str(body.get("start") or "").strip()
    day = str(body.get("day") or "today").strip().lower()  # today | tomorrow
    tznow = _dt.datetime.now(AGENTOS_TZ)
    if start_raw and "T" in start_raw:
        start_dt = _dt.datetime.fromisoformat(start_raw)
    else:
        try:
            hh, mm = (start_raw.split(":") + ["0"])[:2] if ":" in start_raw else (str(tznow.hour), "0")
            cand = tznow.replace(hour=int(hh) % 24, minute=int(mm), second=0, microsecond=0)
        except ValueError:
            cand = (tznow + _dt.timedelta(minutes=30)).replace(second=0, microsecond=0)
        if cand < tznow and day != "tomorrow":
            cand += _dt.timedelta(days=1)  # time already passed today — push to same time tomorrow
        if day == "tomorrow":
            cand += _dt.timedelta(days=1)
        start_dt = cand
    end_dt = start_dt + _dt.timedelta(minutes=duration)

    event = {
        "summary": title,
        "start": {"dateTime": start_dt.isoformat(timespec="seconds")},
        "end": {"dateTime": end_dt.isoformat(timespec="seconds")},
    }
    params = {"calendarId": "primary", "sendUpdates": "none"}
    rc, out, err = _gws_run(["calendar", "events", "insert", "--format", "json",
                             "--params", json.dumps(params), "--json", json.dumps(event)],
                            target["config_dir"], timeout=90)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"calendar insert failed: {(err or out)[:300]}")
    created = _json_tail(out) or {}

    # read-back verification: fetch the event by id
    ev_id = str(created.get("id") or "")
    verified = False
    if ev_id:
        rc2, out2, err2 = _gws_run(["calendar", "events", "get", "--format", "json",
                                    "--params", json.dumps({"calendarId": "primary", "eventId": ev_id})],
                                   target["config_dir"], timeout=60)
        verified = rc2 == 0 and bool(_json_tail(out2))
    # drop the agenda cache so the new event shows on next poll
    agenda_cache = CACHE / "gws-agenda.json"
    if agenda_cache.exists():
        try:
            agenda_cache.unlink()
        except OSError:
            pass
    return {"ok": True, "account": target["name"], "id": ev_id,
            "summary": created.get("summary") or title,
            "start": created.get("start", {}).get("dateTime") or start_dt.isoformat(timespec="seconds"),
            "end": created.get("end", {}).get("dateTime") or end_dt.isoformat(timespec="seconds"),
            "verified": verified}


def _ssh_bin() -> str:
    """Explicit ssh path: a bare 'ssh' can resolve to the Hermes MSIX
    app-container copy (WindowsApps ... git .../ssh.exe), which WinError 5s
    any non-app process that spawns it. System OpenSSH always exists."""
    if os.name == "nt":
        sys_ssh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                               "System32", "OpenSSH", "ssh.exe")
        if os.path.isfile(sys_ssh):
            return sys_ssh
    return shutil.which("ssh") or "ssh"


def _ssh_py(script: str, timeout: int = 30) -> tuple[int, str, str]:
    """Run a python3 snippet on the gateway host — script feeds via stdin
    (`python3 -`), same pattern as _psql, so no remote-shell quoting issues."""
    args = [_ssh_bin(), str(_DB_CFG.get("ssh_host", "db-host")), "python3", "-"]
    try:
        p = subprocess.run(args, input=script, capture_output=True, text=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"


TELEGRAM_SQL_TMPL = """
import sqlite3, json
c = sqlite3.connect('/home/d/.hermes/state.db')
rows = c.execute('''
select s.id, coalesce(s.title,'(untitled)'), s.last_activity_at, s.message_count,
       coalesce(s.chat_type,'dm'), coalesce(s.chat_id,''),
       (select min(m.timestamp) from messages m where m.session_id = s.id),
       (select m.content from messages m where m.session_id = s.id and m.role = 'user'
        and m.active = 1 and m.display_kind is null order by m.timestamp desc limit 1)
from sessions s where s.source = 'telegram' and s.archived = 0 and s.hidden = 0
order by s.last_activity_at desc limit %d''').fetchall()
print(json.dumps([{'id': r[0], 'title': r[1], 'ts': r[2], 'n': r[3],
       'chat_type': r[4], 'chat_id': r[5], 'first_ts': r[6],
       'preview': (r[7] or '')[:160]} for r in rows]))
"""


@router.get("/telegram/chats")
def telegram_chats():
    """Recent Telegram chats from the Jetson gateway's session store."""
    def refetch():
        rc, out, err = _ssh_py(TELEGRAM_SQL_TMPL % 10, timeout=30)
        if rc != 0:
            return None
        idx = out.find("[")
        if idx < 0:
            return None
        try:
            rows = json.loads(out[idx:])
        except json.JSONDecodeError:
            return None
        return {"date": _local_date(), "chats": rows}
    return _cached_json("telegram-chats.json", ttl=120, refetch=refetch)


TELEGRAM_REPLY_TMPL = """
import json, urllib.request, base64
tok = None
for line in open('/home/d/.hermes/.env', errors='ignore'):
    if line.startswith('TELEGRAM_BOT_TOKEN='):
        tok = line.strip().split('=', 1)[1]
if not tok:
    print(json.dumps({'ok': False, 'error': 'no TELEGRAM_BOT_TOKEN in gateway .env'}))
    raise SystemExit
text = base64.b64decode('%s').decode('utf-8')
req = urllib.request.Request('https://api.telegram.org/bot' + tok + '/sendMessage',
    data=json.dumps({'chat_id': '%s', 'text': text}).encode(),
    headers={'Content-Type': 'application/json'})
try:
    r = json.loads(urllib.request.urlopen(req, timeout=15).read())
except Exception as e:
    print(json.dumps({'ok': False, 'error': str(e)[:200]}))
    raise SystemExit
res = r.get('result') or {}
print(json.dumps({'ok': bool(r.get('ok')), 'message_id': res.get('message_id'),
                  'chat_id': (res.get('chat') or {}).get('id')}))
"""


@router.post("/telegram/reply")
def telegram_reply(body: dict = Body(...)):
    """Send a Telegram message as the gateway bot (inline reply from the deck).

    Body: {chat_id, text}. The gateway's own .env holds the bot token — it
    never leaves the Jetson; the reply text travels base64-encoded over ssh
    stdin (same no-quoting pattern as every other _ssh_py call).
    """
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if len(text) > 3000:
        raise HTTPException(status_code=400, detail="reply too long (3000 char max)")
    chat_id = str(body.get("chat_id") or "").strip() or "6936161944"
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    rc, out, err = _ssh_py(TELEGRAM_REPLY_TMPL % (b64, chat_id), timeout=40)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"telegram send failed: {(err or out).strip()[:200]}")
    try:
        res = json.loads(out[out.find("{"):])
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=502, detail="telegram send returned unreadable output") from None
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=f"telegram send failed: {res.get('error', 'unknown')}")
    # drop the chats cache so the new message shows in the preview on next poll
    tc = CACHE / "telegram-chats.json"
    if tc.exists():
        try:
            tc.unlink()
        except OSError:
            pass
    return {"ok": True, "message_id": res.get("message_id"), "chat_id": res.get("chat_id"),
            "verified": bool(res.get("message_id"))}


VOICE_Q = "from:voice.google.com newer_than:30d"


def _voice_parse(headers: dict, snippet: str) -> dict:
    subj = headers.get("Subject", "")
    frm = headers.get("From", "")
    low = subj.lower()
    if "voicemail" in low:
        kind = "voicemail"
    elif "missed call" in low:
        kind = "missed call"
    elif "text message" in low:
        kind = "text"
    else:
        kind = "text"
    # contact: quoted name in From ("(602) 123-4567") or trailing number in Subject
    contact = frm.split("<")[0].strip().strip('"') or subj
    # snippet: strip the Google Voice footer boilerplate and the "Google Voice" prefix
    if snippet.startswith("Google Voice "):
        snippet = snippet[len("Google Voice "):]
    for marker in ("YOUR ACCOUNT HELP", "Help Center", "Google Voice. This email", "To respond to this text"):
        idx = snippet.find(marker)
        if idx > 0:
            snippet = snippet[:idx]
    return {"kind": kind, "contact": contact[:40], "subject": subj[:80],
            "snippet": snippet.strip()[:140], "date": headers.get("Date", "")}


def _fetch_voice_account(config_dir: str) -> tuple[bool, str, list[dict]]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    gws_path = shutil.which("gws") or str(HOME / "AppData" / "Roaming" / "npm" / "gws.cmd")
    if config_dir:
        env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = os.path.normpath(config_dir)
        env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    args = [gws_path, "gmail", "users", "messages", "list", "--format", "json",
            "--params", json.dumps({"userId": "me", "maxResults": 12, "q": VOICE_Q})]
    body = None
    for attempt in range(2):  # gws intermittently 403s back-to-back calls — retry clears it
        rc, out, err = _sh(args, timeout=60, env=env)
        if rc == 0:
            body = _json_tail(out) or {}
            break
        time.sleep(1.5)
    if body is None:
        return False, (err or out)[:160], []
    rows: list[dict] = []
    for m in (body.get("messages") or [])[:12]:
        params = {"userId": "me", "id": m.get("id"), "format": "metadata"}
        got = None
        for attempt in range(2):  # gws intermittently 403s on rapid gets — one retry clears it
            rc2, out2, _ = _sh([gws_path, "gmail", "users", "messages", "get", "--format", "json",
                                "--params", json.dumps(params)], timeout=45, env=env)
            if rc2 == 0:
                got = _json_tail(out2)
                break
            time.sleep(1.0)
        if not got:
            continue
        headers = {h.get("name"): h.get("value") for h in (got.get("payload", {}).get("headers") or [])}
        row = _voice_parse(headers, got.get("snippet", ""))
        row["id"] = str(got.get("id") or "")  # gmail message id — the reply handle
        rows.append(row)
    return True, "", rows


@router.get("/voice/activity")
def voice_activity():
    """Google Voice texts, missed calls and voicemails — they land as Gmail on each account."""
    def refetch():
        accounts = []
        for a in _gws_accounts():
            ok, err, rows = _fetch_voice_account(a["config_dir"])
            accounts.append({"name": a["name"], "ok": ok, "error": err if not ok else "", "items": rows})
        return {"date": _local_date(), "accounts": accounts}
    return _cached_json("gws-voice.json", ttl=180, refetch=refetch)


@router.get("/gws/emails")
def gws_emails():
    """Account email addresses (for Gmail deep links) — cached on disk a week."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / "gws-account-emails.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        data = {}
    changed = False
    out = []
    for a in _gws_accounts():
        email = data.get(a["name"])
        if not email:
            body = None
            for _attempt in range(2):  # gws intermittently 403s back-to-back calls
                rc, outp, _err = _gws_run(["gmail", "users", "getProfile", "--format", "json",
                                           "--params", json.dumps({"userId": "me"})],
                                          a["config_dir"], timeout=60)
                if rc == 0:
                    body = _json_tail(outp)
                    break
                time.sleep(1.5)
            email = str(((body or {}).get("emailAddress")) or "")
            if email:
                data[a["name"]] = email
                changed = True
        out.append({"name": a["name"], "email": email or ""})
    if changed:
        try:
            path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass
    return {"accounts": out}


@router.post("/voice/reply")
def voice_reply(body: dict = Body(...)):
    """Reply to a Google Voice text from the deck.

    GV texts arrive as Gmail from voice.google.com and each notification says
    'To respond to this text message, reply to this email' — replying in that
    thread sends the text through the GV number. We send via `gws gmail +reply`
    (threading handled by the helper) on the account that owns the thread.
    Body: {account, message_id, text}.
    """
    text = str(body.get("text") or "").strip()
    mid = str(body.get("message_id") or "").strip()
    account = str(body.get("account") or "").strip().lower()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if not mid:
        raise HTTPException(status_code=400, detail="message_id is required")
    if len(text) > 1600:
        raise HTTPException(status_code=400, detail="reply too long (1600 char max)")
    target = next((a for a in _gws_accounts() if a["name"].lower() == account), None)
    if target is None:
        raise HTTPException(status_code=400, detail=f"unknown account '{account}'")
    # body goes as a CLI argv — subprocess list form, no shell, so quotes and
    # newlines pass through untouched. The 403-retry rule applies here too.
    args = ["gmail", "+reply", "--message-id", mid, "--body", text]
    rc, out, err = 1, "", ""
    for attempt in range(2):
        rc, out, err = _gws_run(args, target["config_dir"], timeout=90)
        if rc == 0:
            break
        time.sleep(1.5)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"voice reply failed: {(err or out).strip()[:300]}")
    sent = _json_tail(out) or {}
    sent_id = str(sent.get("id") or "")
    # drop the voice cache so the sent reply shows on next poll
    vc = CACHE / "gws-voice.json"
    if vc.exists():
        try:
            vc.unlink()
        except OSError:
            pass
    return {"ok": True, "account": target["name"], "sent_id": sent_id,
            "verified": bool(sent_id)}


@router.delete("/calendar/event")
def calendar_delete(body: dict = Body(...)):
    """Delete one event by id (read-back via delete response)."""
    account = str(body.get("account") or "").strip().lower()
    ev_id = str(body.get("id") or "").strip()
    if not ev_id:
        raise HTTPException(status_code=400, detail="id is required")
    accounts = _gws_accounts()
    target = next((a for a in accounts if a["name"].lower() == account), None)
    if target is None:
        raise HTTPException(status_code=400, detail=f"unknown account '{account}'")
    params = {"calendarId": "primary", "eventId": ev_id}
    rc, out, err = _gws_run(["calendar", "events", "delete", "--params", json.dumps(params)],
                            target["config_dir"], timeout=60)
    agenda_cache = CACHE / "gws-agenda.json"
    if agenda_cache.exists():
        try:
            agenda_cache.unlink()
        except OSError:
            pass
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"calendar delete failed: {(err or out)[:300]}")
    return {"ok": True, "account": target["name"], "id": ev_id}


# ---------------------------------------------------------------- status


# Instance services come from agentos.yaml — nothing personal in the repo.
SERVICE_PINGS = [
    {"name": str(s["name"]), "url": str(s["url"])}
    for s in (_CFG.get("services") or [])
    if isinstance(s, dict) and s.get("name") and s.get("url")
]


def _ping(url: str) -> dict:
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "agentos/0.1"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return {"ok": True, "code": r.status, "ms": int((time.monotonic() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001 - report any failure as a red status
        return {"ok": False, "error": str(e)[:120], "ms": int((time.monotonic() - t0) * 1000)}


UPTIME_FILE = CACHE / "uptime-history.json"


def _record_uptime(services: list[dict]) -> None:
    """Append latency samples per service; keep the last 40 checks."""
    try:
        hist = json.loads(UPTIME_FILE.read_text(encoding="utf-8")) if UPTIME_FILE.exists() else {}
    except (json.JSONDecodeError, OSError):
        hist = {}
    for s in services:
        if s.get("up") is None:
            continue
        arr = hist.setdefault(s["name"], [])
        arr.append({"t": _dt.datetime.now().isoformat(timespec="seconds"),
                    "ok": bool(s["up"]), "ms": s.get("ms")})
        hist[s["name"]] = arr[-40:]
    CACHE.mkdir(parents=True, exist_ok=True)
    UPTIME_FILE.write_text(json.dumps(hist), encoding="utf-8")


def _apps_notes() -> dict:
    if not APPS_FILE.exists():
        return {}
    try:
        data = yaml.safe_load(APPS_FILE.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}
    apps = data.get("apps") if isinstance(data, dict) else None
    return {a["name"]: a for a in (apps or []) if isinstance(a, dict) and "name" in a}


@router.get("/status")
def status():
    notes = _apps_notes()
    services = []
    for svc in SERVICE_PINGS:
        r = _ping(svc["url"])
        note = notes.get(svc["name"], {})
        services.append({
            "name": svc["name"],
            "url": svc["url"],
            "up": bool(r.get("ok")),
            "ms": r.get("ms"),
            "detail": r.get("code") or r.get("error") or "",
            "note": note.get("note", ""),
            "status_note": note.get("status", ""),
            "updated": note.get("updated", ""),
        })
    extra_notes = [
        {"name": k, "up": None, "detail": "", "note": v.get("note", ""), "status_note": v.get("status", ""), "updated": v.get("updated", "")}
        for k, v in notes.items()
        if k not in {s["name"] for s in SERVICE_PINGS}
    ]
    all_rows = services + extra_notes
    try:
        _record_uptime(all_rows)
    except OSError:
        pass  # history is best-effort; the live status must not fail
    hist = {}
    try:
        hist = json.loads(UPTIME_FILE.read_text(encoding="utf-8")) if UPTIME_FILE.exists() else {}
    except (json.JSONDecodeError, OSError):
        pass
    for s in all_rows:
        rows = hist.get(s["name"]) or []
        s["history"] = [{"ms": r.get("ms"), "ok": r.get("ok")} for r in rows[-20:]]
    return {"date": _local_date(), "services": all_rows}


# ---------------------------------------------------------------- todos
# The personal todo list lives on the dedicated kanban board `personal`
# (durable, shared: the telegram bot's standing rule in SOUL.md points it
# here, and the JARVIS deck reads/writes the same board via sqlite — no
# dependency on the CLI's *current* board). The telegram todo_list bridge
# stays as a fallback for items the bot stored in session state instead;
# those are fuzzy-deduped against board titles so nothing shows twice.

PERSONAL_BOARD = str(_CFG.get("personal_board") or "personal")
_OPEN_STATUSES = {"todo", "ready", "blocked", "review", "scheduled"}


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _titles_similar(a: str, b: str) -> bool:
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.72


def _personal_board_tasks() -> list[dict]:
    """All tasks on the personal board, read straight from its sqlite DB."""
    db = _HERMES_HOME / "kanban" / "boards" / PERSONAL_BOARD / "kanban.db"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(
            "select id, title, status, priority, assignee,"
            " coalesce(completed_at, started_at, created_at)"
            " from tasks order by created_at desc limit 200"
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return []
    return [
        {"id": tid, "title": (title or "")[:140], "status": status or "todo",
         "priority": prio or 0, "assignee": assignee or "", "source": "kanban", "at": ts}
        for tid, title, status, prio, assignee, ts in rows
    ]


def _tg_notify(text: str) -> bool:
    """Fire-and-forget push to the telegram home channel via `hermes send`."""
    if not _CFG.get("telegram_notify", True):
        return False
    rc, _, _ = _sh(["hermes", "send", "--to", "telegram", text], timeout=45)
    return rc == 0


@router.get("/todos")
def todos():
    board = _personal_board_tasks()
    rows = [t for t in board if t["status"] in _OPEN_STATUSES]
    # telegram session-store bridge — only items with no board twin survive
    for t in _session_todos():
        if not any(_titles_similar(t["title"], bt["title"]) for bt in board):
            rows.append(t)
    rows.sort(key=lambda t: (-t.get("priority", 0), t.get("status", "")))
    return {"tasks": rows, "total_open": len(rows), "board": PERSONAL_BOARD}


@router.post("/todos/create")
def todos_create(body: dict = Body(...)):
    """Create a task on the personal board (no assignee — stays on the board)."""
    title = str(body.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")
    title = title[:200]
    rc, out, err = _sh(
        ["hermes", "kanban", "--board", PERSONAL_BOARD, "create", title, "--json"], timeout=40)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"kanban create failed: {err.strip()[:300]}")
    try:
        task = json.loads(out)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="kanban create returned non-JSON") from None
    sent = _tg_notify(f"📝 Added to your list (deck): {title}")
    return {"ok": True, "id": task.get("id"), "status": task.get("status"),
            "title": title, "notified": sent}


@router.post("/todos/complete")
def todos_complete(body: dict = Body(...)):
    """Complete a personal todo.

    Board task -> `hermes kanban complete`. Telegram-bridge item (session
    todo_list store, no durable write path) -> record it as a completed
    task on the board so the completion is durable and visible everywhere.
    """
    tid = str(body.get("id") or "").strip()
    title = str(body.get("title") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="id is required")
    if tid.startswith("tg:"):
        if not title:
            raise HTTPException(status_code=400, detail="title required for telegram items")
        rc, out, err = _sh(
            ["hermes", "kanban", "--board", PERSONAL_BOARD, "create", title[:200], "--json"],
            timeout=40)
        if rc != 0:
            raise HTTPException(status_code=502, detail=f"kanban create failed: {err.strip()[:300]}")
        try:
            tid = json.loads(out).get("id") or ""
        except json.JSONDecodeError:
            raise HTTPException(status_code=502, detail="kanban create returned non-JSON") from None
        if not tid:
            raise HTTPException(status_code=502, detail="kanban create returned no id")
    rc, out, err = _sh(
        ["hermes", "kanban", "--board", PERSONAL_BOARD, "complete", tid,
         "--result", "completed from JARVIS deck"], timeout=40)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"kanban complete failed: {err.strip()[:300]}")
    sent = _tg_notify(f"✅ Completed (deck): {title or tid}")
    return {"ok": True, "id": tid, "notified": sent}


# ---------------------------------------------------------------- goals


@router.get("/goals")
def goals_get():
    if not GOALS_FILE.exists():
        return {"text": "", "missing": True}
    return {"text": GOALS_FILE.read_text(encoding="utf-8"), "missing": False}


@router.post("/goals")
def goals_set(text: str = Body(..., embed=True)):
    if len(text) > 60_000:
        raise HTTPException(status_code=413, detail="goals file too large")
    AGENTOS.mkdir(parents=True, exist_ok=True)
    GOALS_FILE.write_text(text, encoding="utf-8")
    return {"ok": True, "bytes": len(text)}


# ---------------------------------------------------------------- brief


BRIEF_PROMPT = """You are the chief of staff for {persona}. \
Write today's operational brief. Use ONLY the data provided below; do not invent numbers.

Data:
{context}

Write the brief in markdown, under 350 words, zero fluff, in this order:
1. **Top priorities today** (max 3, tied to goals where possible)
2. **Business** (bookings, revenue, pipeline — cite the numbers given)
3. **Projects & apps** (anything down or needing attention)
4. **Tasks** (top open items worth acting on today — fold in any open quick jots that belong there)
5. **Watch list** (risks, stale items)
No greeting, no closing, no offers to do more.
"""


@router.get("/brief/today")
def brief_today():
    path = CACHE / f"brief-{_local_date()}.md"
    if path.exists():
        return {"brief": path.read_text(encoding="utf-8"), "generated_at": path.stat().st_mtime, "date": _local_date()}
    return {"brief": None, "date": _local_date()}


def _brief_context() -> str:
    parts = []
    try:
        parts.append("## Goals\n" + GOALS_FILE.read_text(encoding="utf-8"))
    except OSError:
        parts.append("## Goals\n(no goals file)")
    try:
        parts.append("## Metrics (live)\n" + json.dumps(metrics(), default=str))
    except HTTPException as e:
        parts.append(f"## Metrics\n(unavailable: {e.detail})")
    try:
        parts.append("## Services\n" + json.dumps(status()["services"], default=str))
    except Exception as e:  # noqa: BLE001
        parts.append(f"## Services\n(unavailable: {e})")
    try:
        parts.append("## Open tasks\n" + json.dumps(todos()["tasks"], default=str))
    except HTTPException as e:
        parts.append(f"## Open tasks\n(unavailable: {e.detail})")
    try:  # quick jots from the Notes card (synced to Google Tasks) — feed open ones to the brief
        jots = [n.get("text", "").strip() for n in _notes_load()
                if not n.get("done") and str(n.get("text", "")).strip()]
        parts.append("## Quick notes (open jots)\n" + ("\n".join("- " + t for t in jots) if jots else "(none open)"))
    except Exception:  # noqa: BLE001
        parts.append("## Quick notes (open jots)\n(unavailable)")
    try:  # slim card data so spoken dashboard questions about these cards answer instantly
        ag = []
        for a in (calendar_agenda().get("accounts") or []):
            for e in a.get("items") or []:
                ag.append({"event": e.get("summary"), "when": e.get("when"),
                           "all_day": e.get("all_day"), "calendar": e.get("calendar"),
                           "account": a.get("name")})
        parts.append("## Calendar\n" + json.dumps(ag, default=str))
    except Exception:  # noqa: BLE001
        parts.append("## Calendar\n(unavailable)")
    try:
        vx = []
        for a in (voice_activity().get("accounts") or []):
            for v in (a.get("items") or [])[:6]:
                vx.append({"kind": v.get("kind"), "contact": v.get("contact"),
                           "snippet": v.get("snippet"), "date": v.get("date"),
                           "account": a.get("name")})
        parts.append("## Google Voice (texts/calls, 30d)\n" + json.dumps(vx, default=str))
    except Exception:  # noqa: BLE001
        parts.append("## Google Voice\n(unavailable)")
    try:
        mx = []
        for a in (mail_inbox().get("accounts") or []):
            for m in (a.get("items") or [])[:8]:
                mx.append({"from": m.get("from"), "subject": m.get("subject"),
                           "date": m.get("date"), "account": a.get("name")})
        parts.append("## Inbox (unread, recent)\n" + json.dumps(mx, default=str))
    except Exception:  # noqa: BLE001
        parts.append("## Inbox\n(unavailable)")
    try:
        tx = [{"title": c.get("title"), "messages": c.get("n"), "last": c.get("ts"),
               "preview": c.get("preview")} for c in (telegram_chats().get("chats") or [])[:8]]
        parts.append("## Telegram (with your bot)\n" + json.dumps(tx, default=str))
    except Exception:  # noqa: BLE001
        parts.append("## Telegram\n(unavailable)")
    planner_snap = CACHE / f"planner-{_local_date()}.json"
    try:
        if planner_snap.exists():
            pd = json.loads(planner_snap.read_text(encoding="utf-8"))
            if pd.get("state") == "ok":
                slim = {
                    "focus": pd.get("focus", ""),
                    "open_planner_tasks": [t["text"] for t in pd.get("planner_tasks", []) if not t.get("done")],
                    "inbox_today": [t["text"] for t in pd.get("inbox_today", [])],
                    "inbox_overdue": [t["text"] for t in pd.get("inbox_overdue", [])],
                    "repeating_today_unchecked": [r["text"] for r in pd.get("repeating_today", []) if not r.get("checked_today")],
                    "habits": pd.get("habits", {}),
                    "projects": pd.get("projects", []),
                    "week_focus": pd.get("week_focus", ""),
                }
                parts.append("## ADHD Planner (today)\n" + json.dumps(slim, default=str))
    except Exception as e:  # noqa: BLE001
        parts.append(f"## ADHD Planner\n(unavailable: {e})")
    return "\n\n".join(parts)


# ---- shared dashboard fast-path (sub-10s answers over pre-gathered context) ----

_DASH_CTX: dict = {"t": 0.0, "text": ""}
_DASH_CTX_TTL = 30.0  # brief regeneration forces a fresh gather; chat reuses


def _dash_context(force: bool = False) -> str:
    now = time.time()
    if not force and _DASH_CTX["text"] and now - _DASH_CTX["t"] < _DASH_CTX_TTL:
        return _DASH_CTX["text"]
    text = _brief_context()
    _DASH_CTX["t"] = time.time()
    _DASH_CTX["text"] = text
    return text


_DASH_QUESTION_RE = re.compile(
    r"^\s*(what|what's|whats|where|when|which|who|whose|how|is|are|was|were|do we|did|did i|any|anyone|"
    r"show|list|give me|tell me|summar|remind|status|can|could)\b", re.I)
_DASH_TOPIC_RE = re.compile(
    r"\b(status|service|services|down|lead|leads|job|jobs|revenue|bookings?|pipeline|quote|quotes|"
    r"task|tasks|todo|todos|brief|goal|goals|money|stripe|webull|position|positions|advisor|remediation|"
    r"metrics|calendar|inbox|email|mail|telegram|voice|dashboard|top priorities|watch list|today)\b", re.I)
_DASH_ACTION_RE = re.compile(
    r"\b(restart|reboot|start|stop|kill|fix|repair|diagnose|deploy|run|execute|send|reply|text|call|"
    r"email|write|create|add|complete|check off|delete|remove|schedule|book|generate|refresh|sync|"
    r"update|approve|deny|install|cancel|remember|forget)\b", re.I)


def _dash_is_data_question(q: str) -> bool:
    ql = q.lower().strip()
    if _DASH_ACTION_RE.search(ql):
        return False
    return bool(_DASH_QUESTION_RE.match(ql) and _DASH_TOPIC_RE.search(ql))


_DASH_RECENT: list = []  # (question, answer) — feeds escalation continuity


_DASH_SYSTEM = """You are JARVIS, the assistant on the operations dashboard of {persona}.
Answer the user's question using ONLY the dashboard data below — cite the actual numbers and names.
Concise plain text, under 120 words, no markdown headers, no offers to do more.
If the data below does not contain the answer, or the request needs a REAL ACTION \
(restart, send, create, run anything), reply with exactly one line: [escalate]

DASHBOARD DATA:
{context}
"""


def _dash_fastpath(query: str):
    """Answer dashboard-data questions with one direct completion (~2-6s).

    Returns a dict reply on success, a str escalation-transcript prefix when the
    answer needs the full agent, or None if the query isn't a data question.
    """
    if not _dash_is_data_question(query):
        return None
    try:
        ctx = _dash_context()
        reply = _openrouter_complete(
            [{"role": "system", "content": _DASH_SYSTEM.format(context=ctx, persona=_PERSONA)},
             {"role": "user", "content": query}], timeout=25)
    except Exception:  # noqa: BLE001 — provider/network hiccup: fall through to the agent
        return None
    reply = reply.strip()
    if not reply or reply.lower().startswith("[escalate"):
        prefix = ""
        if _DASH_RECENT:
            turns = "\n".join(f"Q: {q}\nA: {a}" for q, a in _DASH_RECENT[-4:])
            prefix = "Earlier in this dashboard chat:\n" + turns + "\n\n"
        return prefix + query
    _DASH_RECENT.append((query, reply[:400]))
    if len(_DASH_RECENT) > 6:
        _DASH_RECENT.pop(0)
    return {"ok": True, "reply": reply, "date": _local_date(), "fastpath": "dashboard"}


def _openrouter_complete(messages: list, timeout: int = 40) -> str:
    """One direct chat completion (no agent loop, no tools) — the fast path for
    briefs. A full `hermes chat` agent turn takes 60-120s; a single completion
    over pre-gathered context answers in a few seconds."""
    key = _read_env().get("OPENROUTER_API_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY missing — add it in Settings -> API keys")
    # reasoning effort low: glm-5.3-flash otherwise burns ~4k hidden reasoning
    # tokens before writing, tripling the latency — low gives 1-3s total.
    payload = json.dumps({"model": _VOICE_MODEL, "messages": messages,
                          "max_tokens": 1200, "reasoning": {"effort": "low"}}).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=payload,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "HTTP-Referer": "http://localhost:4527", "X-Title": "Jarvis Deck"})
    # Free-tier rate limits (429) hit bursts of brief/dashboard calls — one
    # short retry clears the common case instead of surfacing a 502.
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                last_err = e
                time.sleep(2.5)
                continue
            raise RuntimeError(f"OpenRouter completion failed ({e.code})") from None
        except Exception as e:  # noqa: BLE001 — network/provider errors
            last_err = e
            raise
    raise RuntimeError(f"OpenRouter completion rate-limited: {last_err}")


def _brief_generate_text() -> str:
    """Generate today's brief (one direct completion over pre-gathered context, ~5s).
    Raises HTTPException on failure; shared by the /brief/generate endpoint and
    the /command special-case so dock/spotlight/voice brief commands skip the
    60-120s agent turn."""
    CACHE.mkdir(parents=True, exist_ok=True)
    prompt = BRIEF_PROMPT.format(context=_brief_context(), persona=_PERSONA)
    prompt_file = CACHE / "brief-prompt.txt"
    prompt_file.write_text(prompt, encoding="utf-8")
    try:
        brief = _openrouter_complete(
            [{"role": "user", "content": prompt}], timeout=40)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:  # noqa: BLE001 — urllib/HTTP errors from the provider
        raise HTTPException(status_code=502, detail=f"brief generation failed: {e}")
    if not brief:
        raise HTTPException(status_code=502, detail="brief generation returned empty output")
    path = CACHE / f"brief-{_local_date()}.md"
    path.write_text(brief, encoding="utf-8")
    _DASH_CTX["t"] = 0.0  # brief regeneration forces a fresh gather next time
    return brief


_BRIEF_CMD_RE = re.compile(
    r"\b(generate|make|compile|write|build|run|prepare|draft|do)\b.{0,40}\b(daily )?brief\b"
    r"|\b(daily )?brief\b.{0,40}\b(generate|make|compile|write|build|run|prepare|draft)\b", re.I)


def _brief_speech(brief_md: str) -> str:
    """Short speakable version of the brief: the top-priorities lines only.

    Fish synthesis time scales with length — a full 600-char brief takes
    20-35s of silent wait (too long: mobile browsers kill the stalled media
    request). The top-3 priorities (~250 chars) synthesize in ~6-9s, which
    survives the phone round-trip.
    """
    lines: list[str] = []
    for ln in brief_md.splitlines():
        s = ln.strip()
        if not s or s.startswith(("#", "```")):
            continue
        s = re.sub(r"\*\*|__|`", "", s)
        s = re.sub(r"^\s*[-*\d.)]+\s*", "", s)
        if s:
            lines.append(s)
        if sum(len(x) for x in lines) > 200:
            break
    speech = ". ".join(lines).strip()
    if len(speech) > 240:
        cut = speech.rfind(". ", 0, 240)
        speech = speech[: cut + 1 if cut > 120 else 240]
    if speech and not speech.endswith((".", "!", "?")):
        speech += "."
    return speech


def _brief_cmd(query: str) -> dict | None:
    """'Generate my daily brief' / 'run the daily brief' — the ~5s brief
    pipeline, never the full agent turn. Returns a /command reply dict or None."""
    if not _BRIEF_CMD_RE.search(query):
        return None
    brief = _brief_generate_text()
    return {"ok": True, "reply": brief, "speech": _brief_speech(brief),
            "date": _local_date(), "fastpath": "brief"}


# Inbox-card click phrasing: summarize the unread email "<subject>" from
# <sender> in my <acct> inbox and draft a reply if it needs one.
_MAIL_CMD_RE = re.compile(
    r"\b(summar|read|draft|open)\w*.{0,80}?email\b.{0,40}?\"([^\"]{2,200})\""
    r".{0,40}?from\s+(.+?)\s+in\s+my\s+([a-z0-9_-]{2,30})", re.I | re.S)


def _mail_find(acct: str, subject: str, sender: str):
    """Locate an inbox message by account + subject/sender. Cached /mail/inbox
    rows first (instant), one fresh +triage as fallback.
    Returns (config_dir, row) or None."""
    acct_l, subj_l = acct.lower(), subject.lower().strip()
    snd_l = sender.lower().strip()
    accounts = {a["name"].lower(): (a["config_dir"] or "") for a in _gws_accounts()}
    cfg = accounts.get(acct_l, next(iter(accounts.values()), ""))

    def match(items):
        for r in items or []:
            if subj_l and subj_l not in str(r.get("subject", "")).lower():
                continue
            frm = str(r.get("from", "")).lower()
            if snd_l and snd_l not in frm and snd_l.split("<")[0].strip() not in frm:
                continue
            return r
        return None

    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads((CACHE / "gws-mail.json").read_text(encoding="utf-8"))
        for a in data.get("accounts", []):
            if a.get("name", "").lower() != acct_l:
                continue
            r = match(a.get("items") or [])
            if r:
                return cfg, r
    except (json.JSONDecodeError, OSError):
        pass
    rc, out, _err = _gws_run(["gmail", "+triage", "--max", "25", "--format", "json"], cfg)
    if rc == 0:
        r = match(_parse_triage(_json_tail(out)))
        if r:
            return cfg, r
    return None


def _mail_read_body(config_dir: str, msg_id: str) -> str:
    """Full message body via gws gmail +read (converts HTML to text itself)."""
    rc, out, err = _gws_run(["gmail", "+read", "--id", msg_id, "--format", "json"],
                            config_dir, timeout=45)
    if rc != 0:
        raise RuntimeError((err or out).strip()[:200] or "gws gmail +read failed")
    data = _json_tail(out) or {}
    body = str(data.get("body") or data.get("body_text") or data.get("text") or "").strip()
    return (body or str(data.get("snippet") or ""))[:6000]


_MAIL_PROMPT = """Email in the {acct} inbox:
From: {frm}
Subject: {subject}
Date: {date}

Body:
{body}

You are {persona}, a crisp butler. Reply in plain text (no markdown):
1. A spoken summary of this email — at most 80 words, natural sentences, as if reporting to your employer on the phone. Lead with who it's from and what they want.
2. A line containing only ---
3. A short suggested reply (2-4 sentences) IF the email warrants one; otherwise write exactly: NO REPLY NEEDED"""


def _mail_cmd(query: str) -> dict | None:
    """'summarize the email "<subject>" from <sender> in my <acct> inbox' — the
    inbox card's click phrasing. Fetches the message directly + one completion
    (~4-6s) instead of the 2-5 min agent turn. Returns a /command reply dict,
    or None when the query isn't this shape."""
    m = _MAIL_CMD_RE.search(query)
    if not m:
        return None
    subject, sender, acct = m.group(2), m.group(3), m.group(4)
    found = _mail_find(acct, subject, sender)
    if not found:
        return {"ok": True,
                "reply": "I couldn't find that message in the " + acct +
                         " inbox, sir — it may have scrolled past the recent list. It'll be in the card again if it's recent.",
                "date": _local_date(), "fastpath": "mail"}
    config_dir, row = found
    mid = str(row.get("id") or "")
    try:
        warm = _MAIL_BODIES.get(mid)
        body = warm["body"] if warm else _mail_read_body(config_dir, mid)
        prompt = _MAIL_PROMPT.format(
            acct=acct, frm=row.get("from") or sender, subject=row.get("subject") or subject,
            date=row.get("date") or "unknown", body=body or "(empty body)", persona=_PERSONA)
        text = _openrouter_complete([{"role": "user", "content": prompt}], timeout=45)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=f"email summarize failed: {e}")
    summary, _, draft = text.partition("\n---")
    summary = summary.strip()
    draft = draft.replace("NO REPLY NEEDED", "", 1).strip()
    if not summary:
        summary = text.strip()[:600]
    reply = summary
    if draft and "no reply needed" not in draft.lower():
        reply += "\n\nSuggested reply:\n" + draft
    speech = summary
    if len(speech) > 600:
        cut = speech.rfind(". ", 0, 600)
        speech = speech[: cut + 1 if cut > 300 else 600]
    return {"ok": True, "reply": reply, "speech": speech,
            "date": _local_date(), "fastpath": "mail"}


# ---- card click fastpaths: calendar / telegram / voice / mail-triage --------
# Same contract as _mail_cmd: purpose-built data read + ONE completion, never
# the 2-5 min agent turn. Each returns None when the query isn't its shape.

def _fast_reply(reply: str, fastpath: str, cap: int = 600) -> dict:
    speech = re.sub(r"\s+", " ", reply).strip()
    if len(speech) > cap:
        cut = speech.rfind(". ", 0, 300)
        speech = speech[: cut + 1 if cut > 120 else cap]
        if speech and not speech.endswith(((".", "!", "?"))):
            speech += "."
    return {"ok": True, "reply": reply, "speech": speech,
            "date": _local_date(), "fastpath": fastpath}


_CAL_EVENT_RE = re.compile(r'\btell me about the "([^"]{2,120})" event\b', re.I)
_CAL_PLAN_RE = re.compile(r"\bread my calendar\b.{0,120}?\b(plan my day|time blocks|conflicts)", re.I | re.S)
_CAL_PROMPT = """Calendar events (both accounts, next few days):
{events}

You are {persona}, a crisp butler. Answer in plain text (no markdown), at most 90 words.
Use ONLY the events above — quote actual times. If none apply, say so plainly."""


def _agenda_rows() -> list[dict]:
    try:
        d = json.loads((CACHE / "gws-agenda.json").read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    out = []
    for a in d.get("accounts") or []:
        for e in a.get("items") or []:
            out.append({"event": e.get("summary"), "when": e.get("when"),
                        "all_day": e.get("all_day"), "calendar": e.get("calendar"),
                        "account": a.get("name")})
    return out


def _cal_cmd(query: str) -> dict | None:
    ql = query.lower()
    rows = _agenda_rows()
    ev = _CAL_EVENT_RE.search(query)
    if ev:
        needle = ev.group(1).lower()
        hits = [r for r in rows if needle in str(r.get("event") or "").lower()]
        if not hits:
            return {"ok": True, "reply": "That event isn't on the loaded agenda, sir — "
                    "it may be older than the next few days.", "date": _local_date(),
                    "fastpath": "calendar"}
        events = json.dumps(hits, default=str)
        reply = _openrouter_complete([
            {"role": "system", "content": _CAL_PROMPT.format(events=events, persona=_PERSONA)},
            {"role": "user", "content": "Tell me about this event: " + ev.group(1)}], timeout=30)
    elif _CAL_PLAN_RE.search(ql) and rows:
        events = json.dumps(rows, default=str)
        reply = _openrouter_complete([
            {"role": "system", "content": _CAL_PROMPT.format(events=events, persona=_PERSONA)},
            {"role": "user", "content": "Plan my day: time blocks, conflicts, and what to push."}], timeout=40)
    else:
        return None
    if not reply:
        return None
    return _fast_reply(reply, "calendar")


_TG_CMD_RE = re.compile(r'\bopen my telegram conversation "([^"]{2,120})"', re.I)
TG_THREAD_TMPL = """
import sqlite3, json
c = sqlite3.connect('/home/d/.hermes/state.db')
title = __TITLE__
row = c.execute("select id from sessions where source='telegram' and archived=0 and hidden=0 "
                "and title=? order by last_activity_at desc limit 1", (title,)).fetchone()
if not row:
    print(json.dumps([]))
else:
    ms = c.execute("select role, timestamp, content from messages where session_id=? "
                   "and active=1 and display_kind is null order by timestamp", (row[0],)).fetchall()
    print(json.dumps([{'role': r[0], 'ts': r[1], 'text': (r[2] or '')[:500]} for r in ms[-40:]]))
"""
_TG_PROMPT = """Telegram thread with your bot ("{title}"), oldest last:
{thread}

You are {persona}, a crisp butler. Summarize in plain text (no markdown), at most 90 words:
what was decided / asked, and what is still open. Say "mostly small talk" if that's the truth."""


def _tg_thread(title: str) -> list[dict]:
    rc, out, _err = _ssh_py(TG_THREAD_TMPL.replace("__TITLE__", json.dumps(title)), timeout=30)
    if rc != 0:
        return []
    idx = out.find("[")
    if idx < 0:
        return []
    try:
        return json.loads(out[idx:])
    except json.JSONDecodeError:
        return []


def _tg_cmd(query: str) -> dict | None:
    m = _TG_CMD_RE.search(query)
    if not m:
        return None
    title = m.group(1)
    msgs = _tg_thread(title)
    if not msgs:
        return {"ok": True, "reply": "I couldn't load that Telegram thread from the gateway, sir — "
                "it may have been renamed or archived.", "date": _local_date(), "fastpath": "telegram"}
    thread = "\n".join(f"[{x.get('ts')}] {x.get('role')}: {x.get('text')}" for x in msgs)
    reply = _openrouter_complete([
        {"role": "system", "content": _TG_PROMPT.format(title=title, thread=thread[:12000], persona=_PERSONA)},
        {"role": "user", "content": "Summarize the thread."}], timeout=30)
    if not reply:
        return None
    return _fast_reply(reply, "telegram")


_VOICE_CMD_RE = re.compile(r"\bmy google voice had a (text|missed call|voicemail) with (.+?)\b[\s—-]", re.I)
_VOICE_PROMPT = """Google Voice {kind} with {contact} (account: {acct}), {date}. The Gmail message body
contains the conversation:
{body}

You are {persona}, a crisp butler. Reply in plain text (no markdown):
1. What they need / what was said — at most 80 words, natural spoken sentences.
2. A line containing only ---
3. A short suggested reply (1-3 sentences) IF a response is warranted; otherwise write exactly: NO REPLY NEEDED"""


def _voice_cmd(query: str) -> dict | None:
    m = _VOICE_CMD_RE.search(query)
    if not m:
        return None
    kind, contact = m.group(1).lower(), m.group(2).strip()
    try:
        d = json.loads((CACHE / "gws-voice.json").read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        d = {}
    cfgs = {a["name"].lower(): (a["config_dir"] or "") for a in _gws_accounts()}
    hit = None
    for a in d.get("accounts") or []:
        for v in a.get("items") or []:
            if kind not in str(v.get("kind") or "").lower():
                continue
            if contact.lower() in str(v.get("contact") or "").lower() or str(v.get("contact") or "").lower() in contact.lower():
                hit = (a.get("name", ""), v)
                break
        if hit:
            break
    if not hit:
        return {"ok": True, "reply": "I couldn't find that " + kind + " from " + contact +
                " in the loaded Google Voice list, sir — it may be older than 30 days.",
                "date": _local_date(), "fastpath": "voice"}
    acct, row = hit
    cfg = cfgs.get(acct.lower(), "")
    body = ""
    if row.get("id") and cfg:
        try:
            warm = _MAIL_BODIES.get(str(row["id"]))
            body = warm["body"] if warm else _mail_read_body(cfg, str(row["id"]))
        except Exception:  # noqa: BLE001
            body = ""
    if not body:
        body = str(row.get("snippet") or "(no content loaded)")
    reply = _openrouter_complete([
        {"role": "system", "content": _VOICE_PROMPT.format(
            kind=kind, contact=row.get("contact") or contact, acct=acct,
            date=row.get("date") or "unknown", body=body[:6000], persona=_PERSONA)},
        {"role": "user", "content": "Summarize this " + kind + "."}], timeout=30)
    if not reply:
        return None
    return _fast_reply(reply, "voice")


_TRIAGE_RE = re.compile(r"\btriage\b.{0,80}?\b(unread\s+)?(emails?|inbox)\b", re.I | re.S)
_TRIAGE_PROMPT = """Unread inbox rows across both accounts (subject/from/date):
{rows}

You are {persona}, a crisp butler. Triage in plain text (no markdown), at most 120 words:
1) needs a reply today, 2) can wait, 3) noise. Reference actual senders/subjects."""


def _triage_cmd(query: str) -> dict | None:
    if not _TRIAGE_RE.search(query):
        return None
    rows = []
    try:
        d = json.loads((CACHE / "gws-mail.json").read_text(encoding="utf-8"))
        for a in d.get("accounts") or []:
            for m in (a.get("items") or [])[:12]:
                rows.append({"from": m.get("from"), "subject": m.get("subject"),
                             "date": m.get("date"), "account": a.get("name")})
    except (json.JSONDecodeError, OSError):
        pass
    if not rows:
        return {"ok": True, "reply": "The inbox cache is empty right now, sir — give me a few seconds and ask again.",
                "date": _local_date(), "fastpath": "mail-triage"}
    listing = json.dumps(rows, default=str)
    reply = _openrouter_complete([
        {"role": "system", "content": _TRIAGE_PROMPT.format(rows=listing, persona=_PERSONA)},
        {"role": "user", "content": "Triage my unread email."}], timeout=30)
    if not reply:
        return None
    return _fast_reply(reply, "mail-triage")


# ---------------------------------------------------------------- context prep (warm layer)
# A background thread keeps the dashboard snapshot AND the unread email bodies
# warm, so a card click / spoken request only pays for ONE completion (~2-5s)
# and never for gathering. Without it the first click after idle pays the full
# gather cost (and an email click paid a 2-5 min agent turn before the
# mail fastpath existed).

_PREP_START_GUARD = [False]
_MAIL_BODIES: dict = {}  # msg_id -> {"body": str, "t": epoch} — warmed by the prep thread
_PREP_SECONDS = 300.0
_PREP_STATE: dict = {"ready": False, "warmed_bodies": 0, "last_pass": 0.0}


def _prep_mail_bodies() -> int:
    """Pre-read the bodies of the messages currently listed in the /mail/inbox
    cache (max 4 per account) into _MAIL_BODIES. Per-message failures are
    swallowed — a click falls back to a live +read. Returns warmed count."""
    try:
        data = json.loads((CACHE / "gws-mail.json").read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    accounts = {a["name"].lower(): (a["config_dir"] or "") for a in _gws_accounts()}
    n = 0
    for a in data.get("accounts", []):
        cfg = accounts.get(str(a.get("name", "")).lower())
        if cfg is None or not a.get("ok", True):
            continue
        for row in (a.get("items") or [])[:4]:
            mid = str(row.get("id") or "")
            if not mid or mid in _MAIL_BODIES:
                continue
            try:
                _MAIL_BODIES[mid] = {"body": _mail_read_body(cfg, mid), "t": time.time()}
                n += 1
            except Exception:  # noqa: BLE001 — one bad message must not stall prep
                continue
    cutoff = time.time() - 2 * 86400  # the inbox list has moved on by then
    for k in [k for k, v in _MAIL_BODIES.items() if v["t"] < cutoff]:
        _MAIL_BODIES.pop(k, None)
    return n


def _prep_thread_loop():
    """Every 5 minutes: refresh every card cache (inbox, agenda, voice,
    telegram), warm email bodies, refresh the dashboard snapshot. Staggered
    20s after boot so the TTS prewarm wins the first seconds. The first full
    pass flips _PREP_STATE['ready'] — the frontend's 'warming up' badge clears
    when it does."""
    time.sleep(20)
    while True:
        for warm in (mail_inbox, calendar_agenda, voice_activity, telegram_chats):
            try:
                warm()
            except Exception:  # noqa: BLE001 — prep must never crash the thread
                pass
        try:
            _PREP_STATE["warmed_bodies"] += _prep_mail_bodies()
        except Exception:  # noqa: BLE001
            pass
        try:
            _dash_context(force=True)
        except Exception:  # noqa: BLE001
            pass
        _PREP_STATE["last_pass"] = time.time()
        if not _PREP_STATE["ready"]:
            _PREP_STATE["ready"] = True
        time.sleep(_PREP_SECONDS)


@router.get("/prep/status")
def prep_status():
    """Warming-up indicator for the frontend: 'ready' once the first full
    prep pass has loaded every card cache + email bodies + dash snapshot."""
    age = max(0.0, time.time() - _PREP_STATE["last_pass"]) if _PREP_STATE["last_pass"] else None
    return {"ok": True, "ready": bool(_PREP_STATE["ready"]),
            "warmed_bodies": _PREP_STATE["warmed_bodies"], "last_pass_age": age}


@router.post("/brief/generate")
def brief_generate():
    brief = _brief_generate_text()
    return {"brief": brief, "date": _local_date(), "prompt_file": str(CACHE / "brief-prompt.txt")}


@router.post("/brief/save")
def brief_save(body: dict = Body(...)):
    """Manual edits to today's brief — add/edit/remove items, then save back
    over the generated file. The spoken-script cache for today is dropped so
    'Run Daily Brief' re-reads the edited text."""
    text = str(body.get("brief") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="brief text is empty")
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"brief-{_local_date()}.md"
    path.write_text(text, encoding="utf-8")
    speech = CACHE / "brief-speech-latest.json"
    if speech.exists():
        speech.unlink()
    return {"brief": text, "date": _local_date(), "saved": True}


BROADCAST_MODEL = "gemini-2.5-flash"

BROADCAST_SCHEMA = {
    "type": "object",
    "properties": {
        "speech": {"type": "string"},
        "followUps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["speech", "followUps"],
}

BROADCAST_PROMPT = """You are JARVIS, the voice assistant on the operations dashboard. \
Convert today's daily brief into a spoken announcement plus follow-up suggestions.

Rules:
- speech: AT MOST 90 words of clean speakable prose — no markdown, no bullets, no symbols. \
Pick the TOP THREE things that need D's attention; never enumerate every task or metric \
(summarize the rest as "a few open items"). Cover business numbers (round them for speech) \
and anything down or at risk. Start with a one-line greeting appropriate to the current \
local time given below. Speak TO D, confident chief-of-staff tone, zero fluff. \
Brevity is a feature: shorter is better.
- followUps: 0-5 concrete commands D could give his agent immediately after the brief \
(imperative voice, under 90 characters each, executable via hermes/kanban/hub tools).

Return ONLY JSON matching the schema.

Current local time: {now}

Daily brief:
{brief}
"""


@router.post("/brief/broadcast")
def brief_broadcast():
    """JARVIS read-out: speakable script of today's brief + suggested follow-up commands.

    Cached per brief revision (keyed on the brief file's mtime), so re-running the
    read-out is instant until the brief is regenerated.
    """
    path = CACHE / f"brief-{_local_date()}.md"
    if not path.exists():
        raise HTTPException(status_code=409, detail="no brief for today yet — generate it first")
    brief = path.read_text(encoding="utf-8")
    mtime = int(path.stat().st_mtime)
    cache = CACHE / "brief-speech-latest.json"
    if cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("brief_mtime") == mtime and data.get("speech"):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    env = _read_env()
    key = env.get("GEMINI_API_KEY", "")
    if not key:
        raise HTTPException(status_code=409, detail="GEMINI_API_KEY missing from ~/.hermes/agentos/.env")
    now_local = _dt.datetime.now(AGENTOS_TZ).strftime("%A %B %d, %Y at %I:%M %p")
    payload = {
        "contents": [{"parts": [{"text": BROADCAST_PROMPT.format(brief=brief[:12000], now=now_local)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": BROADCAST_SCHEMA,
            "maxOutputTokens": 2048,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{BROADCAST_MODEL}:generateContent?key={urllib.parse.quote(key)}",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"gemini call failed: {str(e)[:200]}") from None
    cands = resp.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts")) if cands else []
    text = (parts[0].get("text") if parts else "") or ""
    data = _extract_json(text)
    if data is None or not data.get("speech"):
        raise HTTPException(status_code=502, detail=f"unparseable broadcast output: {text[:200]}")
    speech = str(data["speech"]).strip()
    # Hard cap — TTS synthesis wait scales with length (Fish: ~40s for 150
    # words). Trim at a sentence boundary so the cap never ends mid-sentence.
    _SPEECH_CAP = 600  # ~95 words ≈ 25-30s of audio
    if len(speech) > _SPEECH_CAP:
        cut = speech.rfind(". ", 0, _SPEECH_CAP)
        speech = speech[: cut + 1 if cut > 200 else _SPEECH_CAP].rstrip(" ,;:")
        if not speech.endswith((".", "!", "?")):
            speech += "."
    out = {
        "ok": True, "date": _local_date(),
        "speech": speech,
        "followUps": [str(f).strip()[:120] for f in (data.get("followUps") or [])[:6] if str(f).strip()],
        "brief_mtime": mtime,
        "at": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(out, default=str), encoding="utf-8")
    return out


# ---------------------------------------------------------------- jarvis console

DECK_SESSION_FILE = CACHE / "deck-chat-session.txt"


def _deck_session_id() -> str:
    """The rolling deck conversation session — every /command (typed or voice)
    resumes it so Jarvis remembers the chat's earlier turns."""
    try:
        return DECK_SESSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@router.post("/command/reset")
def command_reset():
    """Start a new conversation: drop the rolling deck session + voice history."""
    had = bool(_deck_session_id())
    try:
        DECK_SESSION_FILE.unlink()
    except OSError:
        pass
    _voice_reset()
    return {"ok": True, "cleared": had}


@router.post("/command")
def command(body: dict = Body(...)):
    """Run a natural-language command through the Hermes agent (full tool access).

    This is the Jarvis layer: voice or typed prompts from the dashboard execute
    real actions — kanban tasks, hub queries, scripts, anything hermes chat can do.
    """
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query required")
    if len(query) > 8000:
        raise HTTPException(status_code=400, detail="query too long")
    fast = _memory_fastpath(query)
    if fast:
        return {"ok": True, "reply": fast["reply"], "date": _local_date()}
    if query.lower() in ("/new", "/reset"):
        # start a fresh conversation: drop the rolling deck session
        try:
            DECK_SESSION_FILE.unlink()
        except OSError:
            pass
        return {"ok": True, "reply": "Fresh conversation, sir — history cleared.", "date": _local_date()}
    dash = _dash_fastpath(query)
    if isinstance(dash, dict):
        return dash
    if isinstance(dash, str):
        query = dash  # escalation transcript prefix — agent keeps chat continuity
    brief_cmd = _brief_cmd(query)  # 'Generate my daily brief' — ~5s pipeline, not the agent
    if brief_cmd:
        return brief_cmd
    mail_cmd = _mail_cmd(query)  # inbox-card 'summarize email' click — ~5s pipeline
    if mail_cmd:
        return mail_cmd
    for card_cmd in (_cal_cmd(query), _tg_cmd(query), _voice_cmd(query), _triage_cmd(query)):
        # calendar / telegram / voice / inbox-triage card clicks — one completion each
        if card_cmd:
            return card_cmd
    esc = _escalate_cmd(query)  # 'call me about …' / 'test the call escalation' — one Twilio call
    if esc:
        return esc
    query = _memory_block(query)
    sid = _deck_session_id()
    argv = ["hermes", "chat", "-Q", "--query-file", "-"]
    try:
        agent_model = str(_load_settings().get("agent_model") or "")
    except Exception:  # noqa: BLE001 — settings unreadable must not break the agent
        agent_model = ""
    if agent_model:
        argv += ["-m", agent_model]
    if sid:
        # conversation mode: resume the rolling deck session so Jarvis remembers
        # this chat's earlier turns (voice + typed both land here)
        argv += ["--resume", sid]
    try:
        p = subprocess.run(argv, input=query, capture_output=True, text=True, timeout=600,
                           creationflags=_NO_WINDOW)
        rc, out, err = p.returncode, p.stdout, p.stderr
        if rc != 0 and sid:
            # stale/invalid session id — drop it and answer fresh, once
            try:
                DECK_SESSION_FILE.unlink()
            except OSError:
                pass
            p = subprocess.run([*argv[:5]], input=query, capture_output=True, text=True, timeout=600,
                               creationflags=_NO_WINDOW)
            rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", "command timed out after 600s"
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"command failed: {(err or out).strip()[:300]}")
    # hermes prints the trailing session_id line on STDERR (the reply is on
    # stdout) — scan both, and strip it from the reply if it lands there
    new_sid = ""
    for ln in ((out or "") + "\n" + (err or "")).splitlines():
        if ln.startswith("session_id:") and not new_sid:
            new_sid = ln.split(":", 1)[1].strip()
    lines = [ln for ln in out.strip().splitlines() if not ln.startswith("session_id:")]
    if new_sid:
        try:
            DECK_SESSION_FILE.write_text(new_sid, encoding="utf-8")
        except OSError:
            pass
    reply = "\n".join(lines).strip()
    if not reply:
        raise HTTPException(status_code=502, detail="command returned empty output")
    return {"ok": True, "reply": reply, "date": _local_date()}


# ---------------------------------------------------------------- voice chat (realtime streaming)
#
# The Apollo-style leg: a fast conversational LLM (OpenRouter, SSE streaming)
# whose reply streams to the frontend as NDJSON — one event per sentence — so
# the browser speaks each sentence while the rest is still generating. Requests
# that need REAL actions come back as {t:'agent',cmd} and are routed through
# POST /command (the full agent tool-loop). Typed console input still uses
# /command directly; this path is what push-to-talk hits.

VOICE_HISTORY_FILE = CACHE / "voice-chat-history.json"
_VC_CFG_RAW = _CFG.get("voice_chat")
_VC_CFG = _VC_CFG_RAW if isinstance(_VC_CFG_RAW, dict) else {}
_VOICE_MODEL = str(_VC_CFG.get("model") or "z-ai/glm-5.3-flash")

_VOICE_SYSTEM = """You are JARVIS, the voice assistant of {persona}. You are answering through a VOICE interface — your reply is spoken aloud, sentence by sentence.

Rules:
- Answer conversationally in one to three SHORT sentences. Plain text only: no markdown, no lists, no emoji, no stage directions.
- You have persistent memory below for context; use it, never recite it back.
- If the request needs a REAL ACTION you cannot answer from knowledge alone (restart or diagnose a service, send or reply to a message, create or complete tasks, run a script or command, query the CRM), reply with EXACTLY one line and nothing else:
[[agent]] <the command, phrased as an instruction to the ops agent>
- If something important is ambiguous, ask one short question instead of guessing."""


def _voice_history() -> list:
    if not VOICE_HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(VOICE_HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _voice_hist_append(role: str, content: str) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    hist = _voice_history()
    hist.append({"role": role, "content": content[:4000]})
    VOICE_HISTORY_FILE.write_text(json.dumps(hist[-24:], ensure_ascii=False), encoding="utf-8")


def _voice_reset() -> None:
    try:
        VOICE_HISTORY_FILE.unlink()
    except OSError:
        pass


def _openrouter_stream(messages: list, timeout: int = 90):
    key = _read_env().get("OPENROUTER_API_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY missing — add it in Settings -> API keys")
    payload = json.dumps({"model": _VOICE_MODEL, "messages": messages, "stream": True}).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=payload,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "HTTP-Referer": "http://localhost:4527", "X-Title": "Jarvis Deck"})
    return urllib.request.urlopen(req, timeout=timeout)


_SENTENCE_END = re.compile(r"[.!?…]+(?:\s|$)")


def _drain_sentences(buf: str) -> tuple[list, str]:
    """Split complete sentences off the front of the streaming buffer."""
    out: list[str] = []
    while True:
        m = _SENTENCE_END.search(buf)
        if not m:
            break
        end = m.end()
        while end < len(buf) and buf[end] in '")]\'»':
            end += 1
        sent = buf[:end].strip()
        buf = buf[end:]
        if sent:
            out.append(sent)
    return out, buf.lstrip()


@router.post("/voice/chat")
def voice_chat(body: dict = Body(...)):
    """Streaming voice turn. NDJSON events: {t:'s',text} per sentence,
    {t:'agent',cmd} to hand off to the full agent, {t:'err',msg}, {t:'done'}."""
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query required")
    if len(query) > 8000:
        raise HTTPException(status_code=400, detail="query too long")

    def ev(obj) -> bytes:
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")

    def generate():
        fast = _memory_fastpath(query)
        if fast:
            yield ev({"t": "s", "text": fast["reply"]})
            yield ev({"t": "done"})
            return
        if query.lower() in ("/new", "/reset"):
            _voice_reset()
            try:
                DECK_SESSION_FILE.unlink()
            except OSError:
                pass
            yield ev({"t": "s", "text": "Fresh conversation, sir — history cleared."})
            yield ev({"t": "done"})
            return

        system = _VOICE_SYSTEM.format(persona=_PERSONA)
        mem_block = _memory_block("").strip()
        if mem_block:
            system += "\n\n" + mem_block
        if _dash_is_data_question(query):
            # spoken status/data questions answer from the live dashboard
            # snapshot (cached 30s) — never hallucinate numbers it can see
            system += "\n\nLIVE DASHBOARD DATA (answer from this when it covers the question):\n" + _dash_context()
        messages = ([{"role": "system", "content": system}]
                    + _voice_history()[-16:]
                    + [{"role": "user", "content": query}])
        started = time.time()
        full = ""
        buf = ""
        held: list[str] = []  # sentences withheld once "[[" appears — could be
        try:                  # an [[agent]] marker; never speak that aloud
            resp = _openrouter_stream(messages)
            try:
                for raw in resp:
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    delta = ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content")
                    if not delta:
                        continue
                    full += delta
                    buf += delta
                    sents, buf = _drain_sentences(buf)
                    if "[[" in full:
                        held.extend(sents)
                    else:
                        for s in sents:
                            yield ev({"t": "s", "text": s, "at": round(time.time() - started, 2)})
                if buf.strip() and "[[" not in full:
                    yield ev({"t": "s", "text": buf.strip()})
            finally:
                resp.close()
        except Exception as e:  # surface mid-stream as an event, not a broken pipe
            msg = str(e)[:300]
            if full:
                yield ev({"t": "done", "partial": True, "err": msg})
            else:
                yield ev({"t": "err", "msg": msg})
            return
        m = re.search(r"\[\[agent\]\]\s*(.+)", full)
        if m:
            cmd = m.group(1).strip()
            _voice_hist_append("user", query)
            _voice_hist_append("assistant", "[handed to ops agent: " + cmd + "]")
            yield ev({"t": "agent", "cmd": cmd})
            return
        # "[[" appeared but no complete marker — flush the withheld sentences
        for s in held:
            yield ev({"t": "s", "text": s})
        if buf.strip():
            yield ev({"t": "s", "text": buf.strip()})
        if not full.strip():
            yield ev({"t": "err", "msg": "empty reply"})
            return
        _voice_hist_append("user", query)
        _voice_hist_append("assistant", full)
        yield ev({"t": "done"})

    return StreamingResponse(generate(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/voice/reset")
def voice_reset():
    """Clear the voice-chat rolling history (conversation reset covers both legs)."""
    had = VOICE_HISTORY_FILE.exists()
    _voice_reset()
    return {"ok": True, "cleared": had}


# ---------------------------------------------------------------- advisor

import hashlib as _hashlib
import re as _re

RECS_FILE = AGENTOS / "advisor_recs.json"

ADVISOR_PROMPT = """You are the chief of staff for {persona}.
Read the operational data and the outstanding-recommendation ledger below and decide the
THREE most important concrete actions for today.

Filter every candidate through three strict tiers, in order of urgency:
1. Anything actively breaking production or blocking revenue (down services, lost leads, overdue work)
2. Anything outperforming expectations that deserves more resources NOW
3. Slow operational leaks (things degrading quietly: ignored recommendations, stale tasks, undone habits)

Hard rules:
- Output EXACTLY 3 actions, ranked most urgent first.
- Each action must be concrete and executable (a task someone can start in the next hour), not a theme.
- Use ONLY numbers from the data below. If a source is unavailable, do not guess about it.
- Account for the outstanding-recommendation ledger: recommendations ignored 3+ days must
  appear among the three unless something tier-1 outranks them.

Return STRICT JSON only — no markdown fences, no commentary:
{{"actions":[{{"tier":1,"text":"..."}}]}}

Data:
{context}

Outstanding-recommendation ledger (open items, oldest attention first):
{ledger}
"""


def _load_recs() -> list[dict]:
    if not RECS_FILE.exists():
        return []
    try:
        data = json.loads(RECS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save_recs(recs: list[dict]) -> None:
    AGENTOS.mkdir(parents=True, exist_ok=True)
    RECS_FILE.write_text(json.dumps(recs, indent=2, default=str), encoding="utf-8")


def _rec_id(text: str) -> str:
    return _hashlib.sha1(_re.sub(r"\s+", " ", text.strip().lower()).encode()).hexdigest()[:10]


_SIM_STOPWORDS = set(
    "the a an on of and to for in is are was were be been with at by from as that "
    "this it its not now still when then than or if so we i you your our their "
    "there here has have had do does did done just only also very more most".split()
)


def _texts_similar(a: str, b: str) -> bool:
    """Fuzzy same-item test: the advisor rephrases the same underlying fix on
    different days, so exact-hash ids alone can't catch the repeats. Token
    overlap (significant words, stopwords stripped) over the shorter text:
    calibrated on the live ledger — same-item rephrasings land 0.39-0.98,
    genuinely different items max 0.07."""
    ta = {w for w in _re.sub(r"[^a-z0-9]+", " ", a.lower()).split()
          if len(w) >= 3 and w not in _SIM_STOPWORDS}
    tb = {w for w in _re.sub(r"[^a-z0-9]+", " ", b.lower()).split()
          if len(w) >= 3 and w not in _SIM_STOPWORDS}
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    return inter >= 4 and inter / min(len(ta), len(tb)) >= 0.3


def _dedupe_recs() -> list[dict]:
    """Standard protocol for the accountability loop: collapse repeat items.

    Group open recs by text similarity, keep the OLDEST rec in each group,
    delete the newer duplicates from the ledger. Runs on every accountability
    read, so the card can never show stacked repeats of the same item."""
    recs = _load_recs()
    open_recs = [r for r in recs if r.get("status") == "open"]
    if len(open_recs) < 2:
        return recs
    open_sorted = sorted(open_recs, key=lambda r: (str(r.get("created") or "9999"),))
    kept: list[dict] = []
    drop_ids: set[str] = set()
    for r in open_sorted:
        twin = next((k for k in kept if _texts_similar(k.get("text", ""), r.get("text", ""))), None)
        if twin is None:
            kept.append(r)
        else:
            drop_ids.add(str(r.get("id")))
    if not drop_ids:
        return recs
    recs = [r for r in recs if str(r.get("id")) not in drop_ids]
    _save_recs(recs)
    return recs


def _age_days(iso_date: str) -> int:
    try:
        return max(0, (_dt.date.fromisoformat(_local_date()) - _dt.date.fromisoformat(iso_date)).days)
    except ValueError:
        return 0


def _accountability() -> list[dict]:
    """Deterministic loop: every open rec, oldest first, with days-ignored.
    Standard protocol: repeat items (the advisor rephrases the same fix on
    different days) collapse to the OLDEST row; newer duplicates are deleted
    from the ledger on every read (_dedupe_recs)."""
    rows = []
    for r in _dedupe_recs():
        if r.get("status") != "open":
            continue
        age = _age_days(r.get("created", _local_date()))
        if age < 1:
            continue
        rows.append({"id": r["id"], "text": r.get("text", ""), "tier": r.get("tier"),
                     "age_days": age, "escalated": age >= 3})
    rows.sort(key=lambda r: -r["age_days"])
    return rows


def _ledger_block() -> str:
    rows = _accountability()
    if not rows:
        return "(empty — no outstanding recommendations)"
    return json.dumps(rows, default=str)


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    text = _re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=_re.MULTILINE).strip()
    m = _re.search(r"\{.*\}", text, _re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _run_hermes_prompt(prompt: str, timeout: int = 480) -> str:
    try:
        p = subprocess.run(
            ["hermes", "chat", "-Q", "--query-file", "-"],
            input=prompt, capture_output=True, text=True, timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"timed out after {timeout}s"
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"hermes call failed: {(err or out).strip()[:300]}")
    lines = [ln for ln in out.strip().splitlines() if not ln.startswith("session_id:")]
    reply = "\n".join(lines).strip()
    if not reply:
        raise HTTPException(status_code=502, detail="hermes returned empty output")
    return reply


@router.get("/advisor")
def advisor():
    """Cached advisor actions (if generated today) + live accountability loop."""
    cache = CACHE / f"advisor-{_local_date()}.json"
    actions = []
    generated_at = None
    if cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            actions = data.get("actions", [])
            generated_at = data.get("generated_at")
        except (json.JSONDecodeError, OSError):
            pass
    recs_list = _load_recs()
    recs = {r["id"]: r for r in recs_list}
    for a in actions:
        r = recs.get(a.get("id"))
        if r is None:
            # stale cached id — the rec was deduped into an older twin after
            # this cache was written. Re-bind to the live twin so Done/Kill
            # hit a real ledger row instead of 404ing (a dead id made the row
            # permanently unresolvable from the UI). Open twins win; otherwise
            # the most recently closed one, so a handled item's cached row
            # inherits its closed status and leaves the advisor.
            twins = [x for x in recs_list
                     if _texts_similar(x.get("text", ""), str(a.get("text", "")))]
            twin = next((x for x in twins if x.get("status") == "open"), None)
            if twin is None:
                closed = [x for x in twins if x.get("closed_date")]
                twin = max(closed, key=lambda x: str(x.get("closed_date")), default=None)
            if twin is not None:
                a["id"] = twin["id"]
                r = twin
        if r:
            a["status"] = r.get("status")
    return {"date": _local_date(), "actions": actions, "generated_at": generated_at,
            "accountability": _accountability()}


@router.post("/advisor/generate")
def advisor_generate():
    """Run the advisor: rank today's top-3 actions, merge into the rec ledger."""
    CACHE.mkdir(parents=True, exist_ok=True)
    prompt = ADVISOR_PROMPT.format(context=_dash_context(), ledger=_ledger_block(), persona=_PERSONA)
    # direct completion — the advisor ranks data already gathered; a full agent
    # turn adds 60s+ for zero benefit
    reply = _openrouter_complete([{"role": "user", "content": prompt}], timeout=40)
    data = _extract_json(reply)
    if not data or not isinstance(data.get("actions"), list) or not data["actions"]:
        raise HTTPException(status_code=502, detail=f"advisor returned unparseable output: {reply[:200]}")

    today = _local_date()
    recs = _load_recs()
    by_id = {r["id"]: r for r in recs}
    merged_actions = []
    for a in data["actions"][:3]:
        text = str(a.get("text", "")).strip()
        if not text:
            continue
        rid = _rec_id(text)
        tier = a.get("tier") if a.get("tier") in (1, 2, 3) else 3
        existing = by_id.get(rid)
        if existing is None:
            # same item rephrased across days? merge into the OLDEST open rec
            # instead of creating a duplicate (standard protocol — matches
            # _dedupe_recs, which prunes any that slip through)
            twin = next((r for r in recs if r.get("status") == "open"
                         and _texts_similar(r.get("text", ""), text)), None)
            if twin is not None:
                twin["tier"] = tier
                twin["last_shown"] = today
                rec = twin
            else:
                rec = {"id": rid, "text": text, "tier": tier, "created": today,
                       "last_shown": today, "status": "open"}
                recs.append(rec)
        elif existing.get("status") == "open":
            existing["last_shown"] = today
            existing["tier"] = tier
            rec = existing
        else:
            # done/killed — do not resurrect silently
            continue
        merged_actions.append({"id": rec["id"], "tier": rec["tier"], "text": rec["text"]})
    _save_recs(recs)

    cache = CACHE / f"advisor-{today}.json"
    cache.write_text(json.dumps(
        {"date": today, "actions": merged_actions, "generated_at": _dt.datetime.now().isoformat(timespec="seconds")},
        default=str), encoding="utf-8")
    return {"ok": True, "actions": merged_actions, "date": today}


@router.post("/advisor/action")
def advisor_action(body: dict = Body(...)):
    rid = str(body.get("id") or "")
    action = str(body.get("action") or "")
    if not rid or action not in ("done", "kill"):
        raise HTTPException(status_code=400, detail="id and action ('done'|'kill') required")
    recs = _load_recs()
    for r in recs:
        if r.get("id") == rid and r.get("status") == "open":
            r["status"] = action
            r["closed_date"] = _local_date()
            _save_recs(recs)
            return {"ok": True, "id": rid, "status": action}
    raise HTTPException(status_code=404, detail="recommendation not found or not open")


ADVISOR_RESOLVE_PROMPT = """Decide whether JARVIS's reply means the TASK below is handled.

TASK: {task}

JARVIS'S REPLY (his findings after working on it): {reply}

Rules:
- resolved = true ONLY if the task's goal is confirmed met: verified working, fixed,
  already correct, or nothing left to do. A reply that merely PLANS or promises future
  work ("I will...", "next step is...") is NOT resolved.
- resolved = false when work remains, something failed, or the reply is inconclusive.
- note: one short sentence (max 140 chars) stating the actual finding/outcome.

Return STRICT JSON only — no markdown fences, no commentary:
{{"resolved": true, "note": "..."}}"""


@router.post("/advisor/resolve")
def advisor_resolve(body: dict = Body(...)):
    """Close a rec (or record its finding) from JARVIS's own delegation output.

    Called automatically after an advisor row's delegate/fix agent turn: one fast
    completion classifies the reply — resolved rows leave the advisor immediately,
    open rows keep their latest finding visible."""
    rid = str(body.get("id") or "")
    reply = str(body.get("reply") or "")[:4000]
    if not rid or not reply.strip():
        raise HTTPException(status_code=400, detail="id and reply required")
    recs = _load_recs()
    rec = next((r for r in recs if r.get("id") == rid), None)
    if not rec or rec.get("status") != "open":
        return {"ok": False, "resolved": False, "note": "row already closed"}
    prompt = ADVISOR_RESOLVE_PROMPT.format(task=rec.get("text", "")[:1500], reply=reply[:2500])
    try:
        out = _openrouter_complete([{"role": "user", "content": prompt}], timeout=30)
    except HTTPException as e:
        return {"ok": False, "resolved": False, "note": f"status check failed: {e.detail}"}
    data = _extract_json(out)
    if not data or not isinstance(data.get("resolved"), bool):
        return {"ok": False, "resolved": False, "note": "status check returned no verdict"}
    note = str(data.get("note") or "")[:200]
    if data.get("resolved"):
        rec["status"] = "done"
        rec["closed_date"] = _local_date()
        rec["resolved_note"] = note
    else:
        rec["last_finding"] = note
        rec["finding_date"] = _local_date()
    _save_recs(recs)
    return {"ok": True, "resolved": bool(data.get("resolved")), "note": note, "status": rec["status"]}


# ---------------------------------------------------------------- tools (orbit ring)

def _config_file() -> Path:
    """Hermes config.yaml under whichever home owns the data (desktop app or CLI)."""
    return _hermes_home() / "config.yaml"


@router.get("/tools")
def tools():
    """Enabled plugins + MCP servers from config.yaml — feeds the orbit ring."""
    try:
        cfg = yaml.safe_load(_config_file().read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        cfg = {}
    plugins: list[str] = []
    pel = (cfg.get("plugins") or {}).get("enabled") if isinstance(cfg.get("plugins"), dict) else None
    if isinstance(pel, list):
        plugins = [str(p) for p in pel if isinstance(p, str) and p]
    mcps: list[str] = []
    srv = cfg.get("mcp_servers")
    if isinstance(srv, dict):
        mcps = [k for k, v in srv.items()
                if not (isinstance(v, dict) and v.get("enabled") is False)]
    return {"plugins": plugins, "mcps": mcps}


# ---------------------------------------------------------------- connectors (orbit ring)

# Where each tool/app actually lives — clicking an orbit chip routes here.
MCP_URLS = {
    "github": "https://github.com",
    "postgres": _HUB_URL,  # routed to the instance's business app (hub_url in agentos.yaml)
    "stripe": "https://dashboard.stripe.com",
    "twilio-docs": "https://www.twilio.com/docs",
    "twelve-data": "https://twelvedata.com",
    "context7": "https://context7.com",
    "globalping": "https://globalping.io",
    "deepwiki": "https://deepwiki.com",
    "playwright": "https://playwright.dev",
    "magic": "https://21st.dev",
    "alpaca": "https://app.alpaca.markets",
}

HOSTED_URLS = {
    "cloudflare_mcp": "https://dash.cloudflare.com",
    "higgsfield_mcp": "https://higgsfield.ai",
    "gmail": "https://mail.google.com",
    "notion": "https://www.notion.so",
    "slack": "https://app.slack.com",
    "linear": "https://linear.app",
    "jira": "https://www.atlassian.com/software/jira",
    "airtable": "https://airtable.com",
    "stripe_mcp": "https://dashboard.stripe.com",
    "sendgrid": "https://app.sendgrid.com",
    "sentry_mcp": "https://sentry.io",
    "datadog_mcp": "https://app.datadoghq.com",
    "vercel_mcp": "https://vercel.com",
    "supabase": "https://supabase.com",
    "shopify": "https://admin.shopify.com",
    "todoist_mcp": "https://todoist.com",
    "calendly": "https://calendly.com",
    "asana": "https://app.asana.com",
    "clickup_mcp": "https://app.clickup.com",
    "box": "https://app.box.com",
    "confluence": "https://www.atlassian.com/software/confluence",
    "railway": "https://railway.app",
    "neon_mcp": "https://neon.tech",
    "turso": "https://turso.tech",
    "posthog_mcp": "https://posthog.com",
    "semrush": "https://www.semrush.com",
    "ahrefs_mcp": "https://ahrefs.com",
    "ramp_mcp": "https://app.ramp.com",
    "intercom_mcp": "https://app.intercom.com",
    "apollo": "https://app.apollo.io",
    "peopledatalabs": "https://www.peopledatalabs.com",
    "pandadoc_mcp": "https://app.pandadoc.com",
    "cashfree_payments_mcp": "https://www.cashfree.com",
    "coinbase_agents_mcp": "https://www.coinbase.com",
    "resend_mcp": "https://resend.com",
    "plain": "https://plain.com",
    "metabase": "https://www.metabase.com",
    "granola_mcp": "https://www.granola.ai",
    "circleback_mcp": "https://circleback.ai",
    "canva_mcp": "https://www.canva.com",
    "amplitude_mcp": "https://analytics.amplitude.com",
    "statsig_mcp": "https://statsig.com",
    "customerio_mcp": "https://customer.io",
    "better_stack_mcp": "https://betterstack.com",
    "greptile_mcp": "https://greptile.com",
    "mintlify_mcp": "https://mintlify.com",
    "pylon_mcp": "https://pylon.com",
    "ashby": "https://www.ashbyhq.com",
    "wispr_flow_mcp": "https://www.wisprflow.ai",
    "memelord_mcp": "https://memelord.com",
    "discordbot": "https://discord.com",
    "adobe_marketing_agent_mcp": "https://www.adobe.com",
    "coinbase_wallet_mcp": "https://www.coinbase.com/wallet",
    "clickhouse_mcp": "https://clickhouse.com",
    "plaid_mcp": "https://dashboard.plaid.com",
}

CONNECTORS_URL = "https://portal.nousresearch.com/connectors"

_HOSTED_CACHE: dict = {"at": 0.0, "rows": None}
_HOSTED_CACHE_TTL = 300.0


def _hosted_connectors() -> list[dict]:
    """Hosted connector accounts via the hermes CLI (name + connected state)."""
    now = time.time()
    if _HOSTED_CACHE["rows"] is not None and now - _HOSTED_CACHE["at"] < _HOSTED_CACHE_TTL:
        return _HOSTED_CACHE["rows"]
    rows: list[dict] = []
    rc, out, err = _sh(["hermes", "connectors", "list"], timeout=60)
    if rc == 0:
        for line in out.splitlines():
            m = _re.match(r"^([a-z0-9_]+)\s+(connected|not connected)\s*$", line.strip())
            if m:
                name = m.group(1)
                rows.append({
                    "name": name,
                    "connected": m.group(2) == "connected",
                    "url": HOSTED_URLS.get(name),
                })
    rows.sort(key=lambda r: (not r["connected"], r["name"]))
    _HOSTED_CACHE["at"] = now
    _HOSTED_CACHE["rows"] = rows
    return rows


@router.get("/connectors")
def connectors():
    """Hosted connector accounts + local MCP servers, with click-through URLs."""
    mcps = []
    try:
        cfg = yaml.safe_load(_config_file().read_text(encoding="utf-8")) or {}
        srv = cfg.get("mcp_servers")
        if isinstance(srv, dict):
            for name, val in srv.items():
                disabled = isinstance(val, dict) and val.get("enabled") is False
                mcps.append({"name": str(name), "enabled": not disabled,
                             "url": MCP_URLS.get(str(name))})
            mcps.sort(key=lambda m: (not m["enabled"], m["name"]))
    except (OSError, yaml.YAMLError):
        pass
    hosted = _hosted_connectors()
    return {"date": _local_date(), "hosted": hosted, "mcps": mcps,
            "portal_url": CONNECTORS_URL}


@router.post("/connectors/connect")
def connectors_connect(body: dict = Body(...)):
    """Start the hosted-connector OAuth flow: returns the portal connect URL.

    The CLI prints the URL and then stays alive waiting for the OAuth callback,
    so it is spawned detached with stdout to a scratch file and we poll for the
    URL instead of waiting for exit.
    """
    name = str(body.get("name") or "").strip()
    if not _re.fullmatch(r"[a-z0-9_]{2,40}", name):
        raise HTTPException(status_code=400, detail="invalid connector name")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    out_file = CACHE / f"connect-{name}-{int(time.time() * 1000)}.txt"
    CACHE.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == "nt":
        # CREATE_NO_WINDOW only — do NOT add DETACHED_PROCESS: a detached parent
        # has no console for children to inherit, so console grandchildren
        # (cmd/venv-launcher chains) auto-create a NEW VISIBLE console.
        # NO_WINDOW gives the child a hidden console the whole chain inherits.
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(out_file, "w", encoding="utf-8") as fh:
        subprocess.Popen(
            ["hermes", "connectors", "connect", name],
            stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env=env, creationflags=flags,
        )
    url = None
    deadline = time.time() + 20
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            text = out_file.read_text(encoding="utf-8")
        except OSError:
            continue
        m = _re.search(r"https://portal\.nousresearch\.com/connect/[A-Za-z0-9]+", text)
        if m:
            url = m.group(0)
            break
    try:
        out_file.unlink()
    except OSError:
        pass  # the detached CLI may still hold the file open; harmless
    if not url:
        raise HTTPException(status_code=502, detail=f"no connect URL appeared within 20s for {name}")
    _HOSTED_CACHE["at"] = 0.0  # state may change after the user finishes OAuth
    _HOSTED_CACHE["rows"] = None
    return {"ok": True, "name": name, "url": url}


# ---------------------------------------------------------------- tts (JARVIS voice)

_TTS_CACHE_TTL = 7 * 86400  # a week of voice lines is plenty; prune lazily

_TTS_GEMINI_MODEL = "gemini-2.5-flash-preview-tts"
_TTS_GEMINI_STYLE = (
    "You are JARVIS, the composed British AI butler from the Iron Man films. "
    "Speak with a refined, calm, articulate British RP accent: measured pace, "
    "warm confidence, dry understated wit, precise enunciation. Read naturally:\n\n"
)


def _saved_tts_voice() -> str:
    # _load_settings is defined near the end of this module; the TTS prewarm
    # thread can call this at import time, before that line executes. Fall
    # back to "" (yaml defaults) instead of crashing the prewarm thread.
    try:
        return str(_load_settings().get("tts_voice") or "").strip()
    except NameError:
        return ""


def _tts_cfg(voice_override: str | None = None) -> dict:
    tts_cfg = _CFG.get("tts") if isinstance(_CFG.get("tts"), dict) else {}
    # The Settings-panel voice picker is authoritative: a saved (or per-request)
    # edge voice switches the provider to edge-tts; a fish:<model-id> value
    # switches to Fish Audio. Empty → agentos.yaml defaults.
    override = str(voice_override or _saved_tts_voice() or "").strip()
    if override.startswith("fish:"):
        ref = override.split(":", 1)[1].strip()
        return {
            "provider": "fish",
            "voice": override,
            "rate": str(tts_cfg.get("rate") or "+4%"),
            "gemini_voice": str(tts_cfg.get("gemini_voice") or "Charon"),
            "fish_ref": ref,
            "fish_model": str(tts_cfg.get("fish_model") or "s2.1-pro-free"),
        }
    if override:
        return {
            "provider": "edge",
            "voice": override,
            "rate": str(tts_cfg.get("rate") or "+4%"),
            "gemini_voice": str(tts_cfg.get("gemini_voice") or "Charon"),
            "fish_ref": str(tts_cfg.get("fish_reference") or ""),
            "fish_model": str(tts_cfg.get("fish_model") or "s2.1-pro-free"),
        }
    return {
        "provider": str(tts_cfg.get("provider") or "gemini").strip().lower(),
        "voice": str(tts_cfg.get("voice") or "en-GB-RyanNeural"),
        "rate": str(tts_cfg.get("rate") or "+4%"),
        "gemini_voice": str(tts_cfg.get("gemini_voice") or "Charon"),
        "fish_ref": str(tts_cfg.get("fish_reference") or ""),
        "fish_model": str(tts_cfg.get("fish_model") or "s2.1-pro-free"),
    }


def _tts_stream(text: str, voice: str, rate: str):
    """Async generator: edge-tts chunks as they arrive, teed to a cache file."""
    import asyncio as _asyncio
    import edge_tts

    async def _gen():
        comm = edge_tts.Communicate(text, voice, rate=rate)
        tmp = CACHE / f"tts-{_hashlib.sha1((voice + '|' + rate + '|' + text).encode('utf-8')).hexdigest()[:16]}.mp3.part"
        CACHE.mkdir(parents=True, exist_ok=True)
        first = True
        try:
            with open(tmp, "wb") as fh:
                async for chunk in comm.stream():
                    if chunk["type"] == "audio":
                        if first:
                            first = False
                            yield chunk["data"]  # header bytes go out immediately
                        else:
                            yield chunk["data"]
                        fh.write(chunk["data"])
            tmp.rename(tmp.with_suffix(""))
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    return _gen


def _tts_gemini_wav(text: str, voice: str) -> bytes:
    """Synthesize via Gemini TTS (style-prompted JARVIS) -> full WAV bytes."""
    import base64 as _base64
    import io as _io
    import json as _json
    import urllib.request as _urllib
    import wave as _wave
    from pathlib import Path as _Path

    import os as _os
    key = _os.environ.get("GEMINI_API_KEY")
    if not key:
        env_file = _Path.home() / ".hermes" / "agentos" / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("GEMINI_API_KEY"):
                    key = line.split("=", 1)[1].strip().strip('"')
                    break
    if not key:
        raise RuntimeError("no GEMINI_API_KEY in agentos .env")
    body = _json.dumps({
        "contents": [{"parts": [{"text": _TTS_GEMINI_STYLE + text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }).encode("utf-8")
    req = _urllib.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{_TTS_GEMINI_MODEL}:generateContent?key={key}",
        data=body, headers={"Content-Type": "application/json"})
    with _urllib.urlopen(req, timeout=120) as resp:
        r = _json.load(resp)
    pcm = _base64.b64decode(r["candidates"][0]["content"]["parts"][0]["inlineData"]["data"])
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)
    return buf.getvalue()


def _tts_fish_mp3(text: str, reference_id: str, model: str) -> bytes:
    """Synthesize via Fish Audio POST /v1/tts -> full mp3 bytes.

    reference_id is a fish.audio voice-model id (the Jarvis MCU voice is
    612b878b113047d9a770c069c8b4fdfe). Model header selects s2.1-pro-free
    (free tier) by default; 401/402/429 map to actionable messages.
    """
    import json as _json
    import os as _os
    import urllib.error as _urlerr
    import urllib.request as _urllib

    key = _read_env().get("FISH_API_KEY") or _os.environ.get("FISH_API_KEY")
    if not key:
        raise RuntimeError(
            "no FISH_API_KEY in agentos .env — add it in Settings "
            "(fish.audio > Get your API key)")
    body = _json.dumps({
        "text": text,
        "reference_id": reference_id,
        "format": "mp3",
        "latency": "balanced",
    }).encode("utf-8")
    req = _urllib.Request(
        "https://api.fish.audio/v1/tts",
        data=body,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "model": model,
        })
    try:
        with _urllib.urlopen(req, timeout=120) as resp:
            data = resp.read()
    except _urlerr.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except OSError:
            pass
        hints = {
            401: "invalid FISH_API_KEY — re-copy it from fish.audio API keys",
            402: "Fish Audio credit needed — switch to the free model or add API credit",
            400: "bad voice model id (" + reference_id[:8] + "…)",
            429: "Fish Audio rate limit — wait a moment and retry",
        }
        raise RuntimeError(
            f"Fish Audio TTS failed ({e.code}): {hints.get(e.code, detail or 'request error')}"
        ) from None
    except OSError as e:
        raise RuntimeError(f"Fish Audio TTS unreachable: {e}") from None
    if not data:
        raise RuntimeError("Fish Audio TTS returned empty audio")
    return data


def _tts_audio_response(text: str, force_provider: str | None = None,
                        voice_override: str | None = None):
    cfg = _tts_cfg(voice_override)
    provider = force_provider or cfg["provider"]
    # Fish Audio (cloned/community voices, e.g. Jarvis MCU). Cache full mp3s;
    # a failure surfaces as 502 with the actionable message — no silent edge
    # fallback, which would mask a misconfigured key as "the wrong voice".
    if provider == "fish" and cfg.get("fish_ref"):
        import hashlib as _hashlib
        fkey = _hashlib.sha1(("fish|" + cfg["fish_ref"] + "|" + cfg["fish_model"] + "|" + text)
                             .encode("utf-8")).hexdigest()[:16]
        CACHE.mkdir(parents=True, exist_ok=True)
        fout = CACHE / f"tts-fish-{fkey}.mp3"
        if fout.exists() and fout.stat().st_size > 0:
            return Response(content=fout.read_bytes(), media_type="audio/mpeg")
        try:
            mp3 = _tts_fish_mp3(text, cfg["fish_ref"], cfg["fish_model"])
        except RuntimeError as e:
            raise HTTPException(status_code=502, detail=str(e)) from None
        fout.write_bytes(mp3)
        return Response(content=mp3, media_type="audio/mpeg")
    if provider == "gemini":
        import hashlib as _hashlib
        gkey = _hashlib.sha1((provider + "|" + cfg["gemini_voice"] + "|" + text).encode("utf-8")).hexdigest()[:16]
        CACHE.mkdir(parents=True, exist_ok=True)
        gout = CACHE / f"tts-{gkey}.wav"
        if gout.exists() and gout.stat().st_size > 0:
            return Response(content=gout.read_bytes(), media_type="audio/wav")
        try:
            wav = _tts_gemini_wav(text, cfg["gemini_voice"])
            gout.write_bytes(wav)
            return Response(content=wav, media_type="audio/wav")
        except Exception:
            pass  # fall through to edge-tts
    voice, rate = cfg["voice"], cfg["rate"]
    import hashlib as _hashlib
    key = _hashlib.sha1((voice + "|" + rate + "|" + text).encode("utf-8")).hexdigest()[:16]
    CACHE.mkdir(parents=True, exist_ok=True)
    out = CACHE / f"tts-{key}.mp3"
    if out.exists() and out.stat().st_size > 0:
        return Response(content=out.read_bytes(), media_type="audio/mpeg")
    try:
        import edge_tts  # noqa: F401 — availability check before streaming starts
    except ImportError:
        raise HTTPException(status_code=501, detail="edge-tts not installed in the agentos venv") from None
    from fastapi.responses import StreamingResponse
    # Prune stale cache entries lazily (best-effort).
    try:
        now = time.time()
        for f in CACHE.glob("tts-*.mp3") if hasattr(CACHE, "glob") else []:
            if now - f.stat().st_mtime > _TTS_CACHE_TTL:
                f.unlink(missing_ok=True)
    except OSError:
        pass
    return StreamingResponse(_tts_stream(text, voice, rate)(), media_type="audio/mpeg")


# Near-instant verbal acks for briefs/actions: short edge-tts lines, pre-warmed
# at startup so the browser gets cache-speed audio (single-digit ms) the moment
# D clicks — the slower styled reply (Gemini) follows when it's ready.
_TTS_ACK_PHRASES = [
    "Generating brief now, sir",
    "Right away, sir",
    "On it, sir",
    "At once, sir",
    "Working on it now, sir",
]


def _tts_prewarm_acks() -> None:
    import asyncio as _asyncio

    def _run():
        if _tts_cfg()["provider"] == "fish":
            return  # cloned voice: don't burn Fish Audio calls at startup
        for phrase in _TTS_ACK_PHRASES:
            try:
                cfg = _tts_cfg()
                key = _hashlib.sha1((cfg["voice"] + "|" + cfg["rate"] + "|" + phrase).encode("utf-8")).hexdigest()[:16]
                out = CACHE / f"tts-{key}.mp3"
                if out.exists() and out.stat().st_size > 0:
                    continue
                tmp = out.with_suffix(".mp3.part")
                async def _gen():
                    import edge_tts
                    comm = edge_tts.Communicate(phrase, cfg["voice"], rate=cfg["rate"])
                    with open(tmp, "wb") as fh:
                        async for chunk in comm.stream():
                            if chunk["type"] == "audio":
                                fh.write(chunk["data"])
                _asyncio.run(_gen())
                tmp.rename(out)
            except Exception:
                pass

    threading.Thread(target=_run, name="tts-prewarm", daemon=True).start()


_tts_prewarm_acks()


_EDGE_VOICE_RE = _re.compile(r"^[A-Za-z][A-Za-z0-9-]{2,40}Neural$")
_FISH_REF_RE = _re.compile(r"^fish:[0-9a-fA-F]{8,64}$")


@router.get("/tts")
def tts_get(text: str = "", ack: str = "", voice: str = ""):
    """Streaming neural TTS — the browser <audio> element starts playing as
    chunks arrive (first sound in well under a second for short lines).
    ack=1 forces the fast edge-tts provider for pre-warmed acknowledgements
    (unless the active voice is a fish:<id> clone — then Fish Audio serves it).
    voice=<override> tests a selection without saving it (edge voice name or
    fish:<model-id>)."""
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > 4000:
        raise HTTPException(status_code=413, detail="text too long for one utterance")
    voice = (voice or "").strip()
    if voice and not (_EDGE_VOICE_RE.match(voice) or _FISH_REF_RE.match(voice)):
        raise HTTPException(status_code=400, detail="invalid voice override")
    cfg = _tts_cfg(voice or None)
    force_edge = bool(ack) and cfg["provider"] != "fish"
    return _tts_audio_response(text, force_provider="edge" if force_edge else None,
                               voice_override=voice or None)


@router.post("/tts")
def tts(body: dict = Body(...)):
    """POST variant returning the full mp3 (used as a compatibility fallback)."""
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > 4000:
        raise HTTPException(status_code=413, detail="text too long for one utterance")
    return _tts_audio_response(text)


# ---------------------------------------------------------------- money

MONEY_SCRIPTS = {
    "stripe": "money_stripe.py",
    "stocks": "money_webull.py",
    "banks": "money_plaid.py",
}


def _run_money(kind: str) -> dict:
    script = AGENTOS / "scripts" / MONEY_SCRIPTS[kind]
    if not script.exists():
        return {"configured": False, "state": "not_installed", "detail": f"{kind} client not installed yet"}
    if not MONEY_VENV_PY.exists():
        return {"configured": False, "state": "no_venv", "detail": "agentos venv missing"}
    snap = CACHE / f"money-{kind}-{_local_date()}.json"
    rc, out, err = _sh([str(MONEY_VENV_PY), str(script)], timeout=90)
    if rc != 0:
        return {"configured": True, "state": "error", "detail": (err or out).strip()[:300]}
    try:
        return json.loads(snap.read_text(encoding="utf-8")) if snap.exists() else json.loads(out)
    except json.JSONDecodeError:
        return {"configured": True, "state": "error", "detail": (out or err).strip()[:300]}


@router.get("/money/summary")
def money_summary():
    env = _read_env()
    out = {"date": _local_date(), "stripe": None, "stocks": None, "banks": None}
    out["stripe"] = (
        _run_money("stripe") if env.get("STRIPE_SECRET_KEY")
        else {"configured": False, "state": "no_key", "detail": "STRIPE_SECRET_KEY missing from ~/.hermes/agentos/.env"}
    )
    out["stocks"] = (
        _run_money("stocks") if (env.get("WEBULL_USERNAME") or env.get("WEBULL_EMAIL"))
        else {"configured": False, "state": "no_creds", "detail": "WEBULL_USERNAME/WEBULL_PASSWORD missing from .env"}
    )
    out["banks"] = (
        _run_money("banks") if env.get("PLAID_CLIENT_ID")
        else {"configured": False, "state": "no_creds", "detail": "PLAID_CLIENT_ID/PLAID_SECRET missing from .env"}
    )
    return out


# ------------------------------------------------- money self-healing (webull)
# The webull session needs an interactive MFA code only D can type, so "fixing
# it automatically" means: open the login console on his desktop + ping Telegram.
WEBULL_LOGIN_FLAG = CACHE / "webull-login-launched.json"


def _launch_webull_login(silent: bool = False) -> dict:
    """Launch webull_login.py.

    silent=True (auto-remediation): no console window — output goes to a log
    file and the Telegram notice points D at the deck's reconnect button.
    silent=False (D clicked reconnect): a visible console opens so he can type
    the MFA code — that step cannot be automated.
    """
    script = AGENTOS / "scripts" / "webull_login.py"
    if not script.exists():
        return {"launched": False, "detail": "webull_login.py not installed"}
    if not MONEY_VENV_PY.exists():
        return {"launched": False, "detail": "agentos venv missing"}
    if silent:
        log = CACHE / "webull-login-silent.log"
        CACHE.mkdir(parents=True, exist_ok=True)
        flags = 0x00000200 | 0x08000000  # new process group + hidden console (NOT detached — see /connectors note)
        try:
            with open(log, "ab") as fh:
                subprocess.Popen(
                    [str(MONEY_VENV_PY), str(script)],
                    creationflags=flags, cwd=str(AGENTOS),
                    stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                )
        except OSError as e:
            return {"launched": False, "detail": str(e)[:200]}
        WEBULL_LOGIN_FLAG.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
        return {"launched": True, "silent": True,
                "detail": "Login retry running silently — click 'reconnect webull' "
                          "in the Money tab when you're ready to type the MFA code."}
    CREATE_NEW_CONSOLE = 0x00000010
    try:
        subprocess.Popen(
            [str(MONEY_VENV_PY), str(script)],
            creationflags=CREATE_NEW_CONSOLE,
            cwd=str(AGENTOS),
        )
    except OSError as e:
        return {"launched": False, "detail": str(e)[:200]}
    WEBULL_LOGIN_FLAG.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    return {"launched": True,
            "detail": "Login window opened — type the MFA code there; positions refresh on the next poll."}


@router.post("/money/webull/login")
def money_webull_login():
    return _launch_webull_login()


@router.post("/money/webull/browser-session")
def money_webull_browser_session(body: dict = Body(...)):
    """Receive Webull web-session material from the user's own browser console.

    The user runs a snippet in DevTools on webull.com that POSTs their
    localStorage/cookies here over loopback — tokens travel machine-local and
    never pass through chat. We keep only auth-relevant entries and write them
    to agentos/cache/webull-browser-session.json for money_webull.py to use.
    """
    ls = body.get("localStorage") or {}
    ck = body.get("cookies") or ""
    keep = {}
    for k, v in (ls.items() if isinstance(ls, dict) else []):
        v = str(v)
        if re.search(r"(?i)token|access|did|region|uuid|device", k) and 8 < len(v) < 4000:
            keep[str(k)] = v
    out = {"received_at": _dt.datetime.now(AGENTOS_TZ).isoformat(timespec="seconds"),
           "keys": sorted(keep), "cookies": str(ck)[:4000]}
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / "webull-browser-session.json").write_text(
        json.dumps({"raw_keys": keep, "meta": out}, indent=1), encoding="utf-8")
    return Response(content=json.dumps({"ok": True, "stored_keys": sorted(keep)}),
                    media_type="application/json",
                    headers={"Access-Control-Allow-Origin": "*"})


@router.options("/money/webull/browser-session")
def money_webull_browser_session_preflight():
    return Response(status_code=204, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    })


# ------------------------------------------------------- planner (ADHD Planner app)

@router.get("/planner/today")
def planner_today():
    script = AGENTOS / "scripts" / "planner_today.py"
    if not script.exists():
        return {"configured": False, "state": "not_installed", "detail": "planner client not installed"}
    if not MONEY_VENV_PY.exists():
        return {"configured": False, "state": "no_venv", "detail": "agentos venv missing"}
    env = _read_env()
    key = env.get("PLANNER_FIREBASE_KEY", "")
    if not key or not Path(key).exists():
        return {"configured": False, "state": "no_key",
                "detail": "Save a Firebase service-account key and set PLANNER_FIREBASE_KEY in ~/.hermes/agentos/.env"}
    rc, out, err = _sh([str(MONEY_VENV_PY), str(script)], timeout=90)
    if rc != 0:
        return {"configured": True, "state": "error", "detail": (err or out).strip()[:300]}
    try:
        snap = CACHE / f"planner-{_local_date()}.json"
        return json.loads(snap.read_text(encoding="utf-8")) if snap.exists() else json.loads(out)
    except json.JSONDecodeError:
        return {"configured": True, "state": "error", "detail": (out or err).strip()[:300]}


def _planner_write(op: str, body: dict) -> dict:
    """add/done/remove against the planner's Firestore (planner_write.py, read-back verified).
    Body: {text} for add; {id, where?} for done/remove. Also busts the today-snapshot cache."""
    script = AGENTOS / "scripts" / "planner_write.py"
    if not script.exists():
        return {"ok": False, "detail": "planner write helper not installed"}
    if not MONEY_VENV_PY.exists():
        return {"ok": False, "detail": "agentos venv missing"}
    text = str(body.get("text", "")).strip()
    task_id = str(body.get("id", "")).strip()
    where = str(body.get("where", "planner")).strip() or "planner"
    args = [str(MONEY_VENV_PY), str(script), op, "--where", where]
    if op == "add":
        if not text:
            return {"ok": False, "detail": "text required"}
        if len(text) > 2000:
            text = text[:2000]
        args += ["--text", text]
    else:
        if not task_id:
            return {"ok": False, "detail": "id required"}
        args += ["--id", task_id]
    rc, out, err = _sh(args, timeout=90)
    try:  # fresh snapshot on next /planner/today read
        (CACHE / f"planner-{_local_date()}.json").unlink(missing_ok=True)
    except OSError:
        pass
    try:
        return json.loads(out.strip().splitlines()[-1]) if out.strip() else {"ok": False, "detail": (err or out).strip()[:300]}
    except json.JSONDecodeError:
        return {"ok": False, "detail": (err or out).strip()[:300]}


@router.post("/planner/add")
def planner_add(body: dict = Body(...)):
    return _planner_write("add", body)


@router.post("/planner/done")
def planner_done(body: dict = Body(...)):
    return _planner_write("done", body)


@router.post("/planner/remove")
def planner_remove(body: dict = Body(...)):
    return _planner_write("remove", body)


# ---------------------------------------------------------------- vision (JARVIS eyes)

VISION_MODEL = "gemini-2.5-flash"

VISION_SCHEMA = {
    "type": "object",
    "properties": {
        "extractedText": {"type": "string"},
        "spokenSummary": {"type": "string"},
        "detailedAnalysis": {"type": "string"},
        "entities": {"type": "array", "items": {"type": "string"}},
        "suggestedActions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["spokenSummary", "detailedAnalysis", "extractedText", "entities", "suggestedActions"],
}

VISION_PROMPT = """You are JARVIS, the visual cortex of D's operations dashboard. \
Analyze the attached image and extract every useful fact.
- extractedText: ALL readable text verbatim (empty string if none).
- spokenSummary: one or two speakable sentences.
- detailedAnalysis: what this screen/image shows, notable numbers, anomalies, anything needing action.
- entities: key names, IDs, tickers, app names, people found.
- suggestedActions: 0-5 concrete follow-up commands D could give his agent ( imperative, short).
Return ONLY JSON matching the schema."""


@router.get("/vision/last")
def vision_last():
    path = CACHE / "vision-last.json"
    if not path.exists():
        return {"ok": False, "detail": "no analysis yet"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"ok": False, "detail": "cached analysis unreadable"}


@router.post("/vision/analyze")
def vision_analyze(body: dict = Body(...)):
    """Analyze a screenshot/image through Gemini and return structured JSON."""
    env = _read_env()
    key = env.get("GEMINI_API_KEY", "")
    if not key:
        raise HTTPException(status_code=409, detail="GEMINI_API_KEY missing from ~/.hermes/agentos/.env")
    data_url = str(body.get("image") or "")
    m = _re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", data_url, _re.DOTALL)
    if not m:
        raise HTTPException(status_code=400, detail="image must be a base64 data URL")
    mime, b64 = m.group(1), m.group(2)
    if len(b64) > 14_000_000:  # ~10 MB decoded
        raise HTTPException(status_code=413, detail="image too large (10MB max)")
    payload = {
        "contents": [{"parts": [
            {"text": VISION_PROMPT},
            {"inline_data": {"mime_type": mime, "data": b64}},
        ]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": VISION_SCHEMA,
            "maxOutputTokens": 4096,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{VISION_MODEL}:generateContent?key={urllib.parse.quote(key)}",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"gemini call failed: {str(e)[:200]}") from None
    cands = resp.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts")) if cands else []
    text = (parts[0].get("text") if parts else "") or ""
    data = _extract_json(text)
    if data is None:
        raise HTTPException(status_code=502, detail=f"gemini returned unparseable output: {text[:200]}")
    out = {"ok": True, "date": _local_date(), "mime": mime,
           "at": _dt.datetime.now().isoformat(timespec="seconds"), **data}
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / "vision-last.json").write_text(json.dumps(out, default=str), encoding="utf-8")
    return out


# ---------------------------------------------------------------- quotes (no-auth market data)

DEFAULT_QUOTE_SYMBOLS = ["SPY", "QQQ", "NVDA", "MSFT"]
DEFAULT_QUOTE_CRYPTO = ["BTC-USD", "ETH-USD"]
_QUOTE_CACHE: dict = {"at": 0.0, "data": None}


def _yahoo_chart(sym: str) -> dict | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=1d&interval=15m"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (agentos dashboard)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            j = json.loads(r.read())
        res = (j.get("chart") or {}).get("result") or []
        if not res:
            return None
        meta = res[0].get("meta", {})
        closes = [c for c in (res[0].get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or (closes[0] if closes else None)
        chg = (price - prev) if (price is not None and prev) else None
        return {"symbol": sym, "price": price,
                "change_pct": (chg / prev * 100) if (chg is not None and prev) else None,
                "series": closes[-80:]}
    except Exception:  # noqa: BLE001
        return None


def _binance(sym: str) -> dict | None:
    # Binance REST is geo-blocked from US hosts (HTTP 451) — crypto rides the
    # same Yahoo chart endpoint as stocks via BTC-USD style tickers instead.
    return _yahoo_chart(sym)


@router.get("/quotes")
def quotes(symbols: str = "", crypto: str = ""):
    """Live quotes with intraday series for sparklines. No auth needed."""
    now = time.time()
    if _QUOTE_CACHE["data"] and now - _QUOTE_CACHE["at"] < 60:
        return _QUOTE_CACHE["data"]
    stocks = [s.strip().upper() for s in symbols.split(",") if s.strip()] or DEFAULT_QUOTE_SYMBOLS
    cryptos = [s.strip().upper() for s in crypto.split(",") if s.strip()] or DEFAULT_QUOTE_CRYPTO
    out = {"date": _local_date(), "stocks": [], "crypto": []}
    for s in stocks[:10]:
        d = _yahoo_chart(s)
        if d:
            out["stocks"].append(d)
    for s in cryptos[:6]:
        d = _binance(s)
        if d:
            out["crypto"].append(d)
    _QUOTE_CACHE["at"] = now
    _QUOTE_CACHE["data"] = out
    return out


# ---------------------------------------------------- agent activity + release board

def _hermes_home() -> Path:
    """The hermes data home: ~/.hermes for CLI-only setups, or AppData/Local/hermes
    when the desktop app owns it (its cron/, kanban/ live there)."""
    for cand in (Path.home() / ".hermes", Path.home() / "AppData" / "Local" / "hermes"):
        if (cand / "cron").exists():
            return cand
    return Path.home() / ".hermes"


_HERMES_HOME = _hermes_home()
# Watched repos for the release board: from agentos.yaml `release_repos`
# (list of {label, repo}), so a public checkout carries no personal topology.
_RELEASE_REPOS = [
    (str(r.get("label") or r["repo"]), str(r["repo"]))
    for r in (_CFG.get("release_repos") or [])
    if isinstance(r, dict) and r.get("repo")
]
_REL_CACHE = {"at": 0.0, "data": None}


def _cron_activity(hours: float = 48.0, limit: int = 12) -> list:
    """Recent cron executions joined with job names."""
    try:
        import sqlite3
        jobs = {}
        jf = _HERMES_HOME / "cron" / "jobs.json"
        if jf.exists():
            j = json.loads(jf.read_text(encoding="utf-8"))
            for it in j.get("jobs", []):
                jobs[it.get("id", "")] = it.get("name", "?")
        db = _HERMES_HOME / "cron" / "executions.db"
        if not db.exists():
            return []
        cut = (time.time() - hours * 3600) * 1000
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(
            "select job_id, status, started_at, finished_at, delivery_outcome, error"
            " from executions where started_at is not null order by started_at desc limit 40"
        ).fetchall()
        con.close()
        out = []
        for job_id, status, started, finished, outcome, err in rows:
            ts = _parse_ts(started)
            if ts and ts * 1000 < cut:
                continue
            out.append({
                "kind": "cron", "name": jobs.get(job_id, job_id[:8]) if job_id else "?",
                "status": status or "?", "at": started, "outcome": outcome or "",
                "error": (err or "")[:140],
            })
            if len(out) >= limit:
                break
        return out
    except Exception:  # noqa: BLE001
        return []


def _parse_ts(v):
    """ISO-ish or epoch-ms string -> epoch seconds."""
    if v is None:
        return None
    try:
        f = float(v)
        return f / 1000.0 if f > 1e11 else f  # epoch-ms vs epoch-s
    except (TypeError, ValueError):
        pass
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def _session_todos() -> list[dict]:
    """Latest Hermes todo_list snapshot from the gateway session store.

    Hermes todo_list state lives in session transcripts (state.db messages),
    not a durable file — the most recent snapshot from a telegram session is
    the live personal list. Returns [{id, title, status}] with kanban-style
    statuses (pending -> todo, in_progress -> ready).
    """
    try:
        import sqlite3
        db = _hermes_home() / "state.db"
        if not db.exists():
            return []
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(
            "select m.content, m.timestamp from messages m"
            " join sessions s on s.id = m.session_id"
            " where s.source = 'telegram' and m.content like '%'||char(34)||'todos'||char(34)||'%'"
            " order by m.timestamp desc limit 25"
        ).fetchall()
        con.close()
        for content, ts in rows:
            try:
                d = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                continue
            todos = d.get("todos")
            if isinstance(todos, list) and "revision" in d:
                out = []
                for t in todos:
                    if not isinstance(t, dict):
                        continue
                    st = str(t.get("status") or "pending")
                    if st in ("completed", "cancelled"):
                        continue
                    out.append({
                        "id": f"tg:{t.get('id') or t.get('content', '')[:20]}",
                        "title": str(t.get("content") or "")[:160],
                        "status": "todo" if st == "pending" else "ready",
                        "priority": 0, "assignee": "telegram",
                        "at": ts, "ts": ts,
                    })
                return out
        return []
    except Exception:  # noqa: BLE001
        return []


def _kanban_activity(limit: int = 10) -> list:
    """Most recent task activity across all kanban boards."""
    import sqlite3
    boards_dir = _HERMES_HOME / "kanban" / "boards"
    if not boards_dir.exists():
        return []
    out = []
    for bdir in sorted(boards_dir.iterdir()):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = con.execute(
                "select title, status, assignee, coalesce(completed_at, started_at, created_at),"
                " coalesce(result,''), priority"
                " from tasks where coalesce(completed_at, started_at, created_at) is not null"
                " order by coalesce(completed_at, started_at, created_at) desc limit 4"
            ).fetchall()
            con.close()
            for title, status, assignee, ts, result, prio in rows:
                out.append({
                    "kind": "task", "board": bdir.name, "title": (title or "")[:90],
                    "status": status or "?", "assignee": assignee or "",
                    "at": ts, "result": (result or "")[:140], "priority": prio or 0,
                })
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda r: (_parse_ts(r["at"]) or 0), reverse=True)
    return out[:limit]


@router.get("/memory")
def memory_galaxy():
    """Nodes for the memory galaxy: kanban tasks, cron jobs, monitored services.

    Each node: {id, source, cluster, label, status, detail, at, ts, color_key}.
    ts = epoch seconds (backend-normalized so the frontend stays dumb).
    """
    nodes: list = []

    # 1. kanban tasks across all boards (recent 60 per board)
    boards_dir = _HERMES_HOME / "kanban" / "boards"
    if boards_dir.exists():
        for bdir in sorted(boards_dir.iterdir()):
            db = bdir / "kanban.db"
            if not db.exists():
                continue
            try:
                import sqlite3
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                rows = con.execute(
                    "select id, title, status, priority, assignee,"
                    " coalesce(completed_at, started_at, created_at)"
                    " from tasks"
                    " order by coalesce(completed_at, started_at, created_at) desc limit 60"
                ).fetchall()
                con.close()
            except Exception:  # noqa: BLE001
                continue
            for tid, title, tstatus, prio, assignee, ts in rows:
                done = (tstatus or "") in ("done", "archived")
                nodes.append({
                    "id": f"task:{bdir.name}:{tid}",
                    "source": "task", "cluster": f"task:{tstatus or '?'}",
                    "label": (title or "(untitled)")[:90],
                    "status": tstatus or "?", "board": bdir.name,
                    "assignee": assignee or "", "priority": prio or 0,
                    "at": ts, "ts": _parse_ts(ts),
                    "color_key": "task_done" if done else "task_open",
                })

    # 1b. personal todos from the telegram todo_list store — glow cyan.
    # Skip items that already exist as kanban tasks (same title) so the
    # migrated personal board doesn't double-render in the galaxy.
    try:
        _kanban_titles = [n["label"] for n in nodes if n.get("source") == "task"]
        for t in _session_todos():
            if any(_titles_similar(t["title"], kt) for kt in _kanban_titles):
                continue
            nodes.append({
                "id": t["id"], "source": "task", "cluster": "task:todo",
                "label": t["title"], "status": t["status"],
                "board": "telegram", "assignee": "telegram", "priority": 0,
                "at": t.get("at"), "ts": t.get("ts"), "color_key": "task_open",
            })
    except Exception:  # noqa: BLE001
        pass

    # 2. cron jobs with last-run outcome
    try:
        jf = _HERMES_HOME / "cron" / "jobs.json"
        jobs = []
        if jf.exists():
            data = json.loads(jf.read_text(encoding="utf-8"))
            jobs = [j for j in data.get("jobs", []) if isinstance(j, dict)]
        db = _HERMES_HOME / "cron" / "executions.db"
        last: dict = {}
        if db.exists():
            import sqlite3
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for jid, jstatus, started, err in con.execute(
                "select job_id, status, started_at, error from executions"
                " where started_at is not null order by started_at desc limit 400"
            ).fetchall():
                if jid and jid not in last:
                    last[jid] = (jstatus or "?", started, (err or "")[:120])
            con.close()
        for j in jobs:
            jid = j.get("id", "")
            info = last.get(jid, ("never", None, ""))
            ok = info[0] in ("completed", "success", "succeeded")
            nodes.append({
                "id": f"cron:{jid}", "source": "cron", "cluster": f"cron:{info[0]}",
                "label": (j.get("name") or jid or "?")[:90],
                "status": info[0],
                "detail": (str(j.get("schedule_display") or j.get("schedule") or "") )[:40],
                "at": info[1], "ts": _parse_ts(info[1]),
                "color_key": "cron_bad" if info[0] in ("failed", "error", "timeout") else "cron_ok",
            })
    except Exception as _e:  # noqa: BLE001 — surface as an error node, never silently drop
        nodes.append({
            "id": "cron:load-error", "source": "cron", "cluster": "cron:error",
            "label": f"cron feed failed: {type(_e).__name__}: {_e}"[:90],
            "status": "error", "detail": "", "at": None, "ts": None,
            "color_key": "cron_bad",
        })

    # 3. monitored services as fixed stars
    for svc in SERVICE_PINGS:
        r = _ping(svc["url"])
        nodes.append({
            "id": f"svc:{svc['name']}", "source": "service", "cluster": "services",
            "label": svc["name"], "status": "up" if r.get("ok") else "down",
            "detail": f"{svc['url']}"[:60], "at": None, "ts": None,
            "color_key": "svc_up" if r.get("ok") else "svc_down",
        })

    return {"date": _local_date(), "count": len(nodes), "nodes": nodes}


@router.get("/agents_activity")
def agents_activity():
    """Recent agent/cron runs + kanban task activity. Read-only, no auth beyond gateway."""
    return {
        "date": _local_date(),
        "cron": _cron_activity(),
        "tasks": _kanban_activity(),
    }


def _gh(*args: str, timeout: int = 20):
    import subprocess
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout,
                          creationflags=_NO_WINDOW)


@router.get("/releases")
def releases():
    """Release + CI status for D's active app repos, via the gh CLI (10 min cache)."""
    import datetime as _dt
    now = time.time()
    if _REL_CACHE["data"] and now - _REL_CACHE["at"] < 600:
        return _REL_CACHE["data"]
    out = []
    for label, repo in _RELEASE_REPOS:
        item = {"label": label, "repo": repo.split("/", 1)[1], "release": None, "ci": None, "pushed": None}
        try:
            r = _gh("api", f"repos/{repo}/releases/latest")
            if r.returncode == 0:
                j = json.loads(r.stdout)
                item["release"] = {"tag": j.get("tag_name"), "name": (j.get("name") or "")[:60],
                                   "at": j.get("published_at"), "prerelease": bool(j.get("prerelease"))}
        except Exception:  # noqa: BLE001
            pass
        try:
            r = _gh("api", f"repos/{repo}/actions/runs?per_page=1")
            if r.returncode == 0:
                runs = json.loads(r.stdout).get("workflow_runs") or []
                if runs:
                    w = runs[0]
                    item["ci"] = {"status": w.get("status"), "conclusion": w.get("conclusion"),
                                  "name": (w.get("name") or "")[:40], "at": w.get("created_at")}
        except Exception:  # noqa: BLE001
            pass
        try:
            r = _gh("api", f"repos/{repo}/commits/HEAD")
            if r.returncode == 0:
                j = json.loads(r.stdout)
                item["pushed"] = (j.get("commit") or {}).get("committer", {}).get("date")
        except Exception:  # noqa: BLE001
            pass
        out.append(item)
    data = {"date": _local_date(), "repos": out}
    _REL_CACHE["at"] = now
    _REL_CACHE["data"] = data
    return data


# ---------------------------------------------------------------- persistent memory (cross-session)

MEMORY_FILE = AGENTOS / "memory.json"


def _load_memory() -> list[dict]:
    if not MEMORY_FILE.exists():
        return []
    try:
        data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        return data.get("facts", []) if isinstance(data, dict) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save_memory(facts: list[dict]) -> None:
    AGENTOS.mkdir(parents=True, exist_ok=True)
    MEMORY_FILE.write_text(json.dumps({"facts": facts[-200:]}, indent=1, default=str), encoding="utf-8")


def _mem_id(text: str) -> str:
    return _hashlib.sha1(_re.sub(r"\s+", " ", text.strip().lower()).encode()).hexdigest()[:10]


@router.get("/memfacts")
def memory_get():
    facts = _load_memory()
    facts_sorted = sorted(facts, key=lambda f: f.get("created", ""), reverse=True)
    return {"facts": facts_sorted[:200], "total": len(facts)}


@router.post("/memfacts")
def memory_add(body: dict = Body(...)):
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if len(text) > 500:
        text = text[:500]
    tags = body.get("tags") if isinstance(body.get("tags"), list) else []
    facts = _load_memory()
    mid = _mem_id(text)
    if any(f.get("id") == mid for f in facts):
        return {"ok": True, "id": mid, "duplicate": True}
    fact = {"id": mid, "text": text, "tags": tags, "source": str(body.get("source") or "deck"),
            "created": _dt.datetime.now().isoformat(timespec="seconds")}
    facts.append(fact)
    _save_memory(facts)
    return {"ok": True, "id": mid, "duplicate": False}


@router.delete("/memfacts")
def memory_delete(body: dict = Body(...)):
    mid = str(body.get("id") or "")
    facts = _load_memory()
    kept = [f for f in facts if f.get("id") != mid]
    if len(kept) == len(facts):
        raise HTTPException(status_code=404, detail="fact not found")
    _save_memory(kept)
    return {"ok": True, "removed": mid}


# ---------------------------------------------------------------- quick notes (local store ⇄ Google Tasks)

_NOTES_CFG = _CFG.get("notes") if isinstance(_CFG.get("notes"), dict) else {}
_NOTES_ACCOUNT = str(_NOTES_CFG.get("account") or "personal")
_NOTES_LIST_TITLE = str(_NOTES_CFG.get("list_title") or "Jarvis Notes")
_NOTES_FILE = AGENTOS / "notes.json"
_NOTES_PULL_T = [0.0]
_NOTES_LOCK = threading.Lock()


def _notes_load() -> list[dict]:
    try:
        data = json.loads(_NOTES_FILE.read_text(encoding="utf-8"))
        return [n for n in data if isinstance(n, dict)] if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _notes_save(notes: list[dict]) -> None:
    _NOTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    _NOTES_FILE.write_text(json.dumps(notes), encoding="utf-8")


def _notes_gws(args: list[str], timeout: int = 60):
    """gws call against the notes account's config dir."""
    acct = next((a for a in _gws_accounts() if a["name"].lower() == _NOTES_ACCOUNT), None)
    return _gws_run(args, (acct or {}).get("config_dir") or "", timeout=timeout)


def _notes_tasklist_id() -> str | None:
    rc, out, _ = _notes_gws(["tasks", "tasklists", "list", "--format", "json"])
    body = _json_tail(out) if rc == 0 else None
    lists = (body or {}).get("items", []) if isinstance(body, dict) else []
    for lst in lists:
        if str(lst.get("title") or "") == _NOTES_LIST_TITLE:
            return str(lst.get("id"))
    # first use — create the list
    rc, out, _ = _notes_gws(["tasks", "tasklists", "insert", "--json",
                             json.dumps({"title": _NOTES_LIST_TITLE}), "--format", "json"])
    body = _json_tail(out) if rc == 0 else None
    return str(body.get("id")) if isinstance(body, dict) and body.get("id") else None


def _notes_push(text: str) -> str | None:
    """Create one Tasks row for a note. Returns the remote task id (read back
    from the insert response) or None on failure — the note stays local and
    the next pull pass retries the push."""
    try:
        tid = _notes_tasklist_id()
        if not tid:
            return None
        lines = text.split("\n", 1)
        payload = {"title": lines[0].strip()[:1000] or "(note)"}
        if len(lines) > 1 and lines[1].strip():
            payload["notes"] = lines[1].strip()
        rc, out, _ = _notes_gws(["tasks", "tasks", "insert", "--params",
                                 json.dumps({"tasklist": tid}), "--json",
                                 json.dumps(payload), "--format", "json"])
        body = _json_tail(out) if rc == 0 else None
        return str(body.get("id")) if isinstance(body, dict) and body.get("id") else None
    except Exception:  # noqa: BLE001 — a sync failure must never lose a local jot
        return None


def _notes_pull() -> list[dict]:
    """Two-way sync pass (must hold _NOTES_LOCK):
    1. import Tasks rows we haven't seen (jots made in the phone app),
    2. adopt remote edits (title/body) and the checked-off state,
    3. tombstone local notes whose task was deleted on the phone — only when
       the list call SUCCEEDED, so a gws hiccup never wipes local notes,
    4. push local notes that never made it to Tasks."""
    notes = _notes_load()
    tid = _notes_tasklist_id()
    if not tid:
        return notes
    rc, out, _ = _notes_gws(["tasks", "tasks", "list", "--params", json.dumps(
        {"tasklist": tid, "maxResults": 100, "showCompleted": True}), "--format", "json"])
    body = _json_tail(out) if rc == 0 else None
    if not isinstance(body, dict):
        return notes  # remote unreadable — keep local as-is, tombstone nothing
    remote = {}
    for t in body.get("items") or []:
        if isinstance(t, dict) and t.get("id") and not t.get("deleted"):
            remote[str(t["id"])] = t
    by_task = {n["task_id"]: n for n in notes if n.get("task_id")}
    for task_id, t in remote.items():
        title = str(t.get("title") or "").strip()
        note_body = str(t.get("notes") or "").strip()
        text = (title + ("\n" + note_body if note_body else "")).strip()
        if not text:
            continue
        if task_id in by_task:
            n = by_task[task_id]
            n["text"] = text
            n["done"] = t.get("status") == "completed"
        else:
            notes.append({"id": _hashlib.sha1((task_id + text).encode()).hexdigest()[:12],
                          "text": text, "ts": time.time(), "task_id": task_id,
                          "done": t.get("status") == "completed"})
    if rc == 0:
        live = set(remote)
        notes = [n for n in notes if not n.get("task_id") or n["task_id"] in live]
        _notes_save(notes)
    for n in notes:
        if not n.get("task_id") and not n.get("push_fail"):
            task_id = _notes_push(n["text"])
            if task_id:
                n["task_id"] = task_id
                _notes_save(notes)
            else:
                n["push_fail"] = True  # retry next pass, not every GET
                _notes_save(notes)
    return notes


@router.get("/notes")
def notes_get():
    with _NOTES_LOCK:
        if time.time() - _NOTES_PULL_T[0] > 60:
            _NOTES_PULL_T[0] = time.time()
            try:
                _notes_pull()
            except Exception:  # noqa: BLE001 — sync must never 500 the card
                pass
        notes = sorted(_notes_load(), key=lambda n: n.get("ts", 0), reverse=True)
    return {"notes": notes[:200], "total": len(notes), "account": _NOTES_ACCOUNT,
            "list": _NOTES_LIST_TITLE}


@router.post("/notes")
def notes_add(body: dict = Body(...)):
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    text = text[:4000]
    with _NOTES_LOCK:
        note = {"id": _hashlib.sha1((text + str(time.time())).encode()).hexdigest()[:12],
                "text": text, "ts": time.time(), "task_id": None, "done": False}
        notes = _notes_load()
        notes.append(note)
        _notes_save(notes)
        task_id = _notes_push(text)
        if task_id:
            note["task_id"] = task_id
            _notes_save(notes)
    return {"ok": True, "id": note["id"], "synced": bool(task_id)}


@router.delete("/notes")
def notes_delete(body: dict = Body(...)):
    nid = str(body.get("id") or "")
    with _NOTES_LOCK:
        notes = _notes_load()
        target = next((n for n in notes if n.get("id") == nid), None)
        if target is None:
            raise HTTPException(status_code=404, detail="note not found")
        notes = [n for n in notes if n.get("id") != nid]
        _notes_save(notes)
        if target.get("task_id"):
            try:
                tid = _notes_tasklist_id()
                if tid:
                    _notes_gws(["tasks", "tasks", "delete", "--params", json.dumps(
                        {"tasklist": tid, "task": target["task_id"]})])
            except Exception:  # noqa: BLE001 — local delete already done
                pass
    return {"ok": True, "removed": nid}


@router.put("/notes")
def notes_edit(body: dict = Body(...)):
    """Edit a note's text. The edit must land in BOTH stores — the pull pass
    adopts remote edits for any note with a task_id, so a local-only change
    would be overwritten on the next sync."""
    nid = str(body.get("id") or "")
    text = str(body.get("text") or "").strip()
    if not nid or not text:
        raise HTTPException(status_code=400, detail="id and text are required")
    text = text[:4000]
    with _NOTES_LOCK:
        notes = _notes_load()
        note = next((n for n in notes if n.get("id") == nid), None)
        if note is None:
            raise HTTPException(status_code=404, detail="note not found")
        note["text"] = text
        _notes_save(notes)
        if note.get("task_id"):
            try:
                tid = _notes_tasklist_id()
                if tid:
                    lines = text.split("\n", 1)
                    payload = {"title": lines[0].strip()[:1000] or "(note)"}
                    if len(lines) > 1 and lines[1].strip():
                        payload["notes"] = lines[1].strip()
                    _notes_gws(["tasks", "tasks", "patch", "--params", json.dumps(
                        {"tasklist": tid, "task": note["task_id"]}),
                        "--json", json.dumps(payload)])
            except Exception:  # noqa: BLE001 — local edit already saved
                pass
    return {"ok": True, "id": nid, "text": text}


# remember/forget fast-paths for /command — no agent call needed
_REMEMBER_RE = re.compile(r"^(?:/remember|please remember|remember)(?: that|:| this)?\s+(.+)$", re.IGNORECASE | re.DOTALL)
_FORGET_RE = re.compile(r"^/forget\s+(.+)$", re.IGNORECASE | re.DOTALL)


def _memory_fastpath(query: str) -> dict | None:
    m = _REMEMBER_RE.match(query.strip())
    if m:
        text = m.group(1).strip()
        if text:
            facts = _load_memory()
            mid = _mem_id(text)
            if any(f.get("id") == mid for f in facts):
                return {"ok": True, "reply": "Already in memory: " + text}
            facts.append({"id": mid, "text": text, "tags": [], "source": "conversation",
                          "created": _dt.datetime.now().isoformat(timespec="seconds")})
            _save_memory(facts)
            return {"ok": True, "reply": "Stored in permanent memory: " + text}
    m = _FORGET_RE.match(query.strip())
    if m:
        needle = m.group(1).strip().lower()
        facts = _load_memory()
        matches = [f for f in facts if needle in f.get("text", "").lower()]
        if not matches:
            close = difflib.get_close_matches(needle, [f.get("text", "") for f in facts], n=3, cutoff=0.4)
            hint = (" Closest: " + "; ".join(close)) if close else ""
            return {"ok": True, "reply": "No memory matches '" + needle + "'." + hint}
        drop = {f["id"] for f in matches}
        _save_memory([f for f in facts if f["id"] not in drop])
        return {"ok": True, "reply": "Forgot " + str(len(matches)) + " memory item(s): " +
                "; ".join(f.get("text", "")[:80] for f in matches[:3])}
    return None


def _memory_block(query: str) -> str:
    """Prepend durable facts so every agent session starts with D's context."""
    facts = _load_memory()
    if not facts:
        return query
    facts_sorted = sorted(facts, key=lambda f: f.get("created", ""), reverse=True)[:40]
    block = ("Persistent memory from previous sessions (background context — use when "
             "relevant, never recite it back):\n" +
             "\n".join("- " + f.get("text", "") for f in facts_sorted) + "\n\n")
    return block + query


# ---------------------------------------------------------------- remediation (approval-gated self-healing)
#
# The scanner pings every configured service on a timer. A down service with a
# `remediation.auto.<name>` restart command in agentos.yaml is restarted
# automatically (cooldown + hourly caps apply); anything else lands in
# `pending` and waits for a one-click APPROVE in the deck (or Telegram notice).

_REMEDIATION_CFG = _CFG.get("remediation") if isinstance(_CFG.get("remediation"), dict) else {}
REMEDIATION_FILE = CACHE / "remediation.json"
_REM_START_GUARD = [False]


def _rem_state() -> dict:
    if REMEDIATION_FILE.exists():
        try:
            data = json.loads(REMEDIATION_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("events", [])
                data.setdefault("pending", [])
                data.setdefault("enabled", None)  # None = follow agentos.yaml
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"events": [], "pending": [], "enabled": None}


def _rem_enabled() -> bool:
    state = _rem_state()
    if state.get("enabled") is not None:
        return bool(state["enabled"])
    return bool(_REMEDIATION_CFG.get("enabled"))


def _rem_save(state: dict) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    state["events"] = state["events"][-80:]
    REMEDIATION_FILE.write_text(json.dumps(state, indent=1, default=str), encoding="utf-8")


def _rem_event(state: dict, kind: str, service: str, detail: str) -> dict:
    ev = {"id": _hashlib.sha1((kind + service + str(time.time())).encode()).hexdigest()[:10],
          "kind": kind, "service": service, "detail": detail[:300],
          "at": _dt.datetime.now().isoformat(timespec="seconds"), "ts_epoch": time.time()}
    state["events"].append(ev)
    return ev


def _rem_auto_map() -> dict:
    m = _REMEDIATION_CFG.get("auto")
    return m if isinstance(m, dict) else {}


def _rem_ping_service(name: str):
    for svc in SERVICE_PINGS:
        if svc["name"] == name:
            r = _ping(svc["url"])
            return bool(r.get("ok")), r.get("ms"), str(r.get("code") or r.get("error") or "")
    return None, None, "unknown service"


def _rem_last_action_ts(state: dict, service: str) -> float:
    for ev in reversed(state["events"]):
        if ev.get("service") == service and ev.get("kind") in ("auto_fixed", "auto_failed", "approved"):
            return float(ev.get("ts_epoch") or 0)
    return 0.0


def _remediation_scan(manual: bool = False) -> dict:
    if not (manual or _rem_enabled()):
        return {"skipped": "disabled"}
    cooldown = int(_REMEDIATION_CFG.get("cooldown_minutes", 30)) * 60
    max_hour = int(_REMEDIATION_CFG.get("max_auto_per_hour", 4))
    auto = _rem_auto_map()
    ignored = {str(x) for x in (_REMEDIATION_CFG.get("ignore") or [])}
    state = _rem_state()
    now = time.time()
    auto_last_hour = [e for e in state["events"]
                      if e.get("kind") in ("auto_fixed", "auto_failed") and now - float(e.get("ts_epoch") or 0) < 3600]
    pending_by_service = {p.get("service"): p for p in state["pending"]}
    actions = []
    for svc in SERVICE_PINGS:
        name = svc["name"]
        if name in ignored:
            continue
        up, ms, detail = _rem_ping_service(name)
        if up:
            stale = pending_by_service.pop(name, None)
            if stale:
                state["pending"] = [p for p in state["pending"] if p.get("id") != stale.get("id")]
                _rem_event(state, "recovered", name, "back online before approval — pending cleared")
                actions.append({"service": name, "result": "recovered"})
            continue
        if name in pending_by_service:
            continue  # already awaiting approval
        cmd = auto.get(name)
        can_auto = (isinstance(cmd, str) and cmd.strip()
                    and len(auto_last_hour) < max_hour
                    and now - _rem_last_action_ts(state, name) >= cooldown)
        if can_auto:
            rc, out = _run_shell_cmd(cmd.strip(), timeout=120)
            time.sleep(8)  # give the service a moment before the recheck
            up2, ms2, detail2 = _rem_ping_service(name)
            kind = "auto_fixed" if up2 else "auto_failed"
            ev = _rem_event(state, kind, name,
                            f"restart rc={rc} {'ok' if rc == 0 else out}; recheck "
                            f"{'200 in ' + str(ms2) + 'ms' if up2 else detail2 or 'still down'}")
            auto_last_hour.append(ev)
            actions.append({"service": name, "result": kind})
            _tg_notify(("🔧 Auto-fixed: " if up2 else "🔧 Auto-restart FAILED: ") + name)
        else:
            pend = {"id": _hashlib.sha1((name + str(now)).encode()).hexdigest()[:10],
                    "service": name, "url": svc["url"], "detail": detail,
                    "cmd": cmd if isinstance(cmd, str) and cmd.strip() else None,
                    "created": _dt.datetime.now().isoformat(timespec="seconds")}
            state["pending"].append(pend)
            actions.append({"service": name, "result": "pending_approval"})
            _tg_notify("⚠️ " + name + " is down and awaiting your approval to fix. Open the deck → // AUTOMATION.")
            # call escalation: a phone CALL for anything that needs a human
            # decision (gated by the Settings toggle (yaml fallback) +
            # per-service cooldown so a flapping service can't ring the
            # operator's phone all day)
            try:
                if _phone_calls_on() and _ESC_CFG.get("auto_rem"):
                    last_call = float(_ESC_CALL_TS.get(name) or 0)
                    if now - last_call >= _ESC_CALL_COOLDOWN_S:
                        _ESC_CALL_TS[name] = now
                        _escalate_call(name + " is down and awaiting your approval to fix.")
            except Exception:  # noqa: BLE001 — escalation must never break the scan
                pass
    # money connectors: read today's cached snapshots (cheap, no live calls).
    # reauth_needed = session expired → open the login console once, then stop
    # nagging (the MFA step is D's; the flag prevents relaunch loops).
    try:
        wsnap = CACHE / ("money-stocks-" + _local_date() + ".json")
        launched_recently = False
        if WEBULL_LOGIN_FLAG.exists():
            try:
                _flag = json.loads(WEBULL_LOGIN_FLAG.read_text(encoding="utf-8"))
                launched_recently = now - float(_flag.get("ts") or 0) < 6 * 3600
            except Exception:  # noqa: BLE001
                launched_recently = False
        if wsnap.exists() and not launched_recently:
            wdata = json.loads(wsnap.read_text(encoding="utf-8"))
            if wdata.get("state") == "reauth_needed" and len(auto_last_hour) < max_hour:
                res = _launch_webull_login(silent=True)
                kind = "auto_fixed" if res.get("launched") else "auto_failed"
                _rem_event(state, kind, "webull-session",
                           res.get("detail") or "webull login retry launched silently")
                auto_last_hour.append({"kind": kind, "ts_epoch": now})
                actions.append({"service": "webull-session",
                                "result": "login_launched" if res.get("launched") else "launch_failed"})
                _tg_notify("📈 Webull session expired — retried the login silently. "
                           "If it still needs MFA, click 'reconnect webull' in the deck's Money tab.")
    except Exception:  # noqa: BLE001 — the money scan must never break the service scan
        pass
    if actions:
        _rem_save(state)
    return {"date": _local_date(), "actions": actions}


def _run_shell_cmd(cmd: str, timeout: int = 120) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()[-400:]
    except subprocess.TimeoutExpired:
        return 124, "timeout after " + str(timeout) + "s"
    except OSError as e:
        return 127, str(e)[:300]


def _rem_thread_loop() -> None:
    interval = max(2, int(_REMEDIATION_CFG.get("scan_minutes", 5))) * 60
    while True:
        time.sleep(interval)
        try:
            _remediation_scan()
        except Exception:  # noqa: BLE001 — the scanner must never die
            pass


if _rem_enabled() and not _REM_START_GUARD[0]:
    _REM_START_GUARD[0] = True
    threading.Thread(target=_rem_thread_loop, daemon=True, name="agentos-remediation").start()

# warm-context prep: dashboard snapshot + email bodies ready before the first click
if not _PREP_START_GUARD[0]:
    _PREP_START_GUARD[0] = True
    threading.Thread(target=_prep_thread_loop, daemon=True, name="agentos-prep").start()


@router.get("/remediation")
def remediation_get():
    state = _rem_state()
    return {"enabled": _rem_enabled(),
            "auto_services": sorted(_rem_auto_map().keys()),
            "pending": state["pending"],
            "events": sorted(state["events"], key=lambda e: e.get("ts_epoch", 0), reverse=True)[:30]}


@router.post("/remediation/config")
def remediation_config(body: dict = Body(...)):
    """Runtime toggle, persisted in the remediation ledger (agentos.yaml stays untouched)."""
    enabled = bool(body.get("enabled"))
    state = _rem_state()
    state["enabled"] = enabled
    _rem_save(state)
    if enabled and not _REM_START_GUARD[0]:
        _REM_START_GUARD[0] = True
        threading.Thread(target=_rem_thread_loop, daemon=True, name="agentos-remediation").start()
    return {"ok": True, "enabled": enabled}


@router.post("/remediation/scan")
def remediation_scan():
    return _remediation_scan(manual=True)


@router.post("/remediation/approve")
def remediation_approve(body: dict = Body(...)):
    pid = str(body.get("id") or "")
    state = _rem_state()
    pend = next((p for p in state["pending"] if p.get("id") == pid), None)
    if not pend:
        raise HTTPException(status_code=404, detail="pending item not found")
    state["pending"] = [p for p in state["pending"] if p.get("id") != pid]
    name = pend.get("service", "")
    if pend.get("cmd"):
        rc, out = _run_shell_cmd(pend["cmd"], timeout=180)
    else:
        ask = (f"Service '{name}' ({pend.get('url')}) is down — {pend.get('detail')}. "
               "Diagnose and fix it, then verify the endpoint returns 200. Report what you did.")
        try:
            out = _run_hermes_prompt(ask, timeout=600)
            rc = 0
        except HTTPException as e:
            rc, out = 1, str(e.detail)[:300]
    time.sleep(6)
    up2, ms2, detail2 = _rem_ping_service(name)
    kind = "approved_fixed" if up2 else "approved_failed"
    _rem_event(state, kind, name,
               f"approved fix rc={rc} {out[:120]}; recheck {'200 in ' + str(ms2) + 'ms' if up2 else detail2 or 'still down'}")
    _rem_save(state)
    _tg_notify(("🔧 Approved fix worked: " if up2 else "🔧 Approved fix did NOT fix: ") + name)
    return {"ok": True, "id": pid, "service": name, "recheck_up": up2, "kind": kind}


@router.post("/remediation/deny")
def remediation_deny(body: dict = Body(...)):
    pid = str(body.get("id") or "")
    state = _rem_state()
    pend = next((p for p in state["pending"] if p.get("id") == pid), None)
    if not pend:
        raise HTTPException(status_code=404, detail="pending item not found")
    state["pending"] = [p for p in state["pending"] if p.get("id") != pid]
    _rem_event(state, "denied", pend.get("service", ""), "dismissed without action")
    _rem_save(state)
    return {"ok": True, "id": pid}


# ---------------------------------------------------------------- call escalation (Twilio voice)
#
# The "flag me when it matters" leg: Jarvis can place a real phone call that
# speaks a short message (Twilio TTS) — for pending-approval escalations, or
# on demand via "call me about X" in the console. Creds come from .env
# (TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN); targets from agentos.yaml:
#
#   escalate:
#     enabled: true           # default when the Settings toggle is unset
#     to: "+155****4567"      # the phone that gets called (the operator)
#     from: "+155****4321"    # a voice-capable Twilio number
#     auto_rem: true          # call on NEW pending-approval escalations
#
# The Settings → "phone calls" toggle (settings.json `phone_calls`) is the
# runtime master switch — it gates EVERY call path (_escalate_call, the
# pending-approval auto-call, "call me" fastpath). An explicit value wins;
# unset defers to the yaml block above.

_ESC_CFG = _CFG.get("escalate") if isinstance(_CFG.get("escalate"), dict) else {}
_ESC_CALL_TS: dict[str, float] = {}  # per-service auto-call cooldown
_ESC_CALL_COOLDOWN_S = 30 * 60       # one auto-call per service per 30 min
_ESC_TWIML_VOICE = str(_ESC_CFG.get("voice") or "Polly.Matthew")


def _phone_calls_on() -> bool:
    """Master gate for every phone call the deck places.

    settings.json `phone_calls` (the Settings toggle) is authoritative,
    including an explicit False; unset defers to agentos.yaml escalate.enabled.
    Defined before _load_settings on purpose — every caller runs at request
    time, never at import.
    """
    try:
        v = _load_settings().get("phone_calls")
        if v is not None:
            return bool(v)
    except Exception:  # noqa: BLE001 — settings unreadable must not block calls
        pass
    return bool(_ESC_CFG.get("enabled") if isinstance(_ESC_CFG, dict) else False)


def _twilio_creds() -> tuple[str, str]:
    """Twilio SID+token: agentos .env first (Settings panel), then Hermes home .env."""
    env = _read_env()
    sid = env.get("TWILIO_ACCOUNT_SID") or os.environ.get("TWILIO_ACCOUNT_SID") or ""
    tok = env.get("TWILIO_AUTH_TOKEN") or os.environ.get("TWILIO_AUTH_TOKEN") or ""
    if sid and tok:
        return sid, tok
    try:
        home_env = Path.home() / ".hermes" / ".env"
        if home_env.exists():
            for line in home_env.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k == "TWILIO_ACCOUNT_SID" and not sid:
                    sid = v
                elif k == "TWILIO_AUTH_TOKEN" and not tok:
                    tok = v
    except OSError:
        pass
    return sid, tok


def _twilio_api(sid: str, tok: str, path: str, data: dict | None = None) -> dict:
    auth = base64.b64encode((sid + ":" + tok).encode()).decode()
    url = "https://api.twilio.com/2010-04-01/Accounts/" + sid + "/" + path
    if data is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST")
    req.add_header("Authorization", "Basic " + auth)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
            msg = str((body.get("message") or "") + " " + str(body.get("code") or "")).strip()
        except Exception:  # noqa: BLE001
            msg = str(e)
        raise RuntimeError("twilio: " + msg[:200]) from None


def _escalate_call(message: str, to: str = "", frm: str = "") -> dict:
    if not _phone_calls_on():
        raise HTTPException(status_code=403, detail=(
            "Phone calls are turned off — enable them in Settings → phone calls"))
    sid, tok = _twilio_creds()
    if not sid or not tok:
        raise HTTPException(status_code=502, detail=(
            "Twilio not configured — add TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN in Settings → API keys"))
    cfg = _ESC_CFG if isinstance(_ESC_CFG, dict) else {}
    to = (to or str(cfg.get("to") or "")).strip()
    frm = (frm or str(cfg.get("from") or cfg.get("from_") or "")).strip()
    if not to:
        raise HTTPException(status_code=502, detail="escalate.to missing in agentos.yaml (who gets called)")
    if not frm:
        raise HTTPException(status_code=502, detail="escalate.from missing in agentos.yaml (your Twilio number)")
    msg = " ".join(str(message or "").split())[:600] or "Something needs your attention."
    safe = (msg.replace("&", "and").replace("<", " ").replace(">", " "))
    say = ('<Response><Say voice="' + _ESC_TWIML_VOICE + '">This is Jarvis. ' + safe + '</Say>'
           '<Pause length="1"/>'
           '<Say voice="' + _ESC_TWIML_VOICE + '">That message again. ' + safe + '</Say></Response>')
    call = _twilio_api(sid, tok, "Calls.json", {"To": to, "From": frm, "Twiml": say})
    call_sid = str(call.get("sid") or "")
    # read-back: poll the call twice so the reply reflects Twilio's real state
    status = str(call.get("status") or "queued")
    for _ in range(2):
        time.sleep(3)
        try:
            status = str(_twilio_api(sid, tok, "Calls/" + call_sid + ".json").get("status") or status)
        except Exception:  # noqa: BLE001 — the call is placed either way
            pass
    return {"ok": True, "sid": call_sid, "to": to, "status": status,
            "verified": status in ("queued", "ringing", "in-progress", "completed")}


@router.get("/escalate/config")
def escalate_config():
    sid, tok = _twilio_creds()
    cfg = _ESC_CFG if isinstance(_ESC_CFG, dict) else {}
    return {"ok": True, "enabled": _phone_calls_on(),
            "yaml_enabled": bool(cfg.get("enabled")), "auto_rem": bool(cfg.get("auto_rem")),
            "to_set": bool(cfg.get("to")), "from_set": bool(cfg.get("from") or cfg.get("from_")),
            "creds_set": bool(sid and tok), "voice": _ESC_TWIML_VOICE}


@router.post("/escalate/call")
def escalate_call(body: dict = Body(...)):
    return _escalate_call(str(body.get("message") or ""), to=str(body.get("to") or ""))


_CALL_RE = re.compile(
    r"^(?:jarvis[,!\s]+)?(?:please\s+)?(?:call|phone|ring)\s+me\b[,\s]*(?:about|on|regarding|with|re:?)?\s*(.*)$",
    re.IGNORECASE | re.DOTALL)
_TEST_CALL_RE = re.compile(r"\b(?:make|run|do|test)\b.{0,24}\btest\s+call\b|\btest\s+the\s+(?:call\s+)?escalation\b",
                           re.IGNORECASE)


def _escalate_cmd(query: str) -> dict | None:
    """/command fastpath: 'call me about …' / 'test the call escalation' → one Twilio call."""
    m = _CALL_RE.match(query.strip())
    msg = ""
    if m and (m.group(1) or "").strip():
        msg = m.group(1).strip()
    elif _TEST_CALL_RE.search(query):
        msg = "Escalation call path test. If you can hear this, Jarvis can reach you by phone."
    else:
        return None
    try:
        r = _escalate_call(msg)
        return {"ok": True, "fastpath": "escalate",
                "reply": "Calling you now, sir — " + (msg[:120] or "test call") +
                         " (call status: " + r["status"] + ").",
                "speech": "Calling you now, sir.", "date": _local_date()}
    except (HTTPException, RuntimeError) as e:
        detail = e.detail if isinstance(e, HTTPException) else str(e)
        return {"ok": False, "fastpath": "escalate", "reply": "Call failed: " + str(detail),
                "date": _local_date()}


# ---------------------------------------------------------------- agent model switcher
#
# Console agent turns run `hermes chat`; the -m flag overrides the model for
# that run (Hermes resolves the provider from the model id). The switcher UI
# lives in Settings -> Appearance; the selection lives in settings.json so it
# survives restarts; empty = the profile default.

_MODEL_SWITCH_CFG = _CFG.get("model_switcher") if isinstance(_CFG.get("model_switcher"), dict) else {}
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,119}$")


@router.get("/model")
def model_get():
    try:
        model = str(_load_settings().get("agent_model") or "")
    except Exception:  # noqa: BLE001
        model = ""
    models = [str(m).strip() for m in (_MODEL_SWITCH_CFG.get("models") or []) if str(m).strip()]
    return {"ok": True, "model": model, "models": models,
            "default": str(_MODEL_SWITCH_CFG.get("default") or "")}


@router.post("/model")
def model_set(body: dict = Body(...)):
    model = str((body or {}).get("model") or "").strip()
    if model and not _MODEL_RE.match(model):
        raise HTTPException(status_code=400, detail="invalid model id")
    cur = _load_settings()
    cur["agent_model"] = model
    SETTINGS_FILE.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return {"ok": True, "model": model}


# ---------------------------------------------------------------- export / import (encrypted bundles)

@router.get("/export")
def export_data():
    return {
        "date": _local_date(),
        "goals": GOALS_FILE.read_text(encoding="utf-8") if GOALS_FILE.exists() else "",
        "recs": _load_recs(),
        "apps": (APPS_FILE.read_text(encoding="utf-8") if APPS_FILE.exists() else ""),
    }


@router.post("/import")
def import_data(body: dict = Body(...)):
    AGENTOS.mkdir(parents=True, exist_ok=True)
    restored = []
    goals = body.get("goals")
    if isinstance(goals, str) and len(goals) <= 60_000:
        GOALS_FILE.write_text(goals, encoding="utf-8")
        restored.append("goals")
    recs = body.get("recs")
    if isinstance(recs, list):
        _save_recs(recs)
        restored.append("recs")
    apps = body.get("apps")
    if isinstance(apps, str) and len(apps) <= 20_000:
        APPS_FILE.write_text(apps, encoding="utf-8")
        restored.append("apps")
    if not restored:
        raise HTTPException(status_code=400, detail="nothing recognizable in bundle")
    return {"ok": True, "restored": restored}


# ---------------------------------------------------------------- settings (deck customization)

SETTINGS_FILE = AGENTOS / "settings.json"

_SETTINGS_DEFAULTS = {
    "tts_voice": "",  # "" = use agentos.yaml voice
    "phone_calls": None,  # None = defer to agentos.yaml escalate.enabled; bool = Settings toggle wins
}

# .env keys the settings panel offers out of the box — a generic catalog any
# user can wire, NOT an instance-specific list. Anything else can still be
# added by name (custom key row); the only hard rule is valid env-var syntax.
# Values are write-only: the panel shows presence (set/missing), never contents.
_SETTINGS_KEYS = {
    "GEMINI_API_KEY": "Google Gemini — AI features",
    "OPENAI_API_KEY": "OpenAI",
    "ANTHROPIC_API_KEY": "Anthropic",
    "OPENROUTER_API_KEY": "OpenRouter",
    "STRIPE_SECRET_KEY": "Stripe — payments",
    "TWILIO_AUTH_TOKEN": "Twilio — SMS/voice",
    "TWILIO_ACCOUNT_SID": "Twilio — SMS/voice (account SID)",
    "SENDGRID_API_KEY": "SendGrid — email",
    "ALPACA_API_KEY": "Alpaca — trading (key id)",
    "ALPACA_SECRET_KEY": "Alpaca — trading (secret)",
    "PLAID_CLIENT_ID": "Plaid — banking (client id)",
    "PLAID_SECRET": "Plaid — banking (secret)",
    "FISH_API_KEY": "Fish Audio — TTS voices (fish.audio)",
}

_ENV_NAME_RE = _re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")


def _load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {**_SETTINGS_DEFAULTS, **data}
    except (json.JSONDecodeError, OSError):
        pass
    return dict(_SETTINGS_DEFAULTS)


@router.get("/settings")
def settings_get():
    env = _read_env()
    keys = {name: {"set": bool(env.get(name)), "hint": hint}
            for name, hint in _SETTINGS_KEYS.items()}
    # keys the user added beyond the catalog show up as custom entries
    for k in sorted(env):
        if k not in keys and _ENV_NAME_RE.match(k):
            keys[k] = {"set": True, "hint": "custom key"}
    return {
        "date": _local_date(),
        "settings": _load_settings(),
        # effective phone-call switch (Settings toggle → yaml fallback) so the
        # toggle renders the truth before its first flip
        "phone_calls": _phone_calls_on(),
        "keys": keys,
    }


@router.post("/settings")
def settings_set(body: dict = Body(...)):
    cur = _load_settings()
    for k, v in body.items():
        if k in _SETTINGS_DEFAULTS:
            dv = _SETTINGS_DEFAULTS[k]
            if dv is None:
                cur[k] = v  # free-form slot: None = defer to agentos.yaml
            else:
                try:
                    cur[k] = type(dv)(v)
                except (TypeError, ValueError):
                    pass
    AGENTOS.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return {"ok": True, "settings": cur, "phone_calls": _phone_calls_on()}


@router.post("/settings/keys")
def settings_set_key(body: dict = Body(...)):
    """Upsert one API key into ~/.hermes/agentos/.env.

    Catalog names (see GET /settings) plus ANY valid ENV_VAR name — the deck is
    a product, so users wire whatever their own stack needs.
    """
    name = str(body.get("name") or "").strip().upper()
    value = str(body.get("value") or "").strip()
    if not _ENV_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="key name must be UPPER_SNAKE (3-64 chars, starts with a letter)")
    if not value:
        raise HTTPException(status_code=400, detail="value required")
    _write_env_key(name, value)
    return {"ok": True, "name": name, "set": True}


@router.delete("/settings/keys")
def settings_delete_key(body: dict = Body(...)):
    name = str(body.get("name") or "").strip().upper()
    if not _ENV_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="invalid key name")
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    kept = [ln for ln in lines if ln.split("=", 1)[0].strip() != name]
    if len(kept) == len(lines):
        raise HTTPException(status_code=404, detail="key not present in .env")
    AGENTOS.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return {"ok": True, "name": name, "removed": True}


def _write_env_key(name: str, value: str) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    out, replaced = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == name:
            out.append(f"{name}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{name}={value}")
    AGENTOS.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")
