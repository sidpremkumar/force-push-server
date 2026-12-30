"""Personal health server: POST /ingest (bearer token) + /mcp (OAuth: AWS Cognito or GitHub)."""
import hmac
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

DB = Path(os.environ["HEALTH_DB"]).expanduser()
INGEST_TOKEN = os.environ["INGEST_TOKEN"]
MAX_BODY = 10 * 1024 * 1024
if len(INGEST_TOKEN) < 32:
    raise SystemExit("INGEST_TOKEN must be at least 32 characters")

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  uuid TEXT PRIMARY KEY, type TEXT NOT NULL, start_ts TEXT NOT NULL,
  end_ts TEXT NOT NULL, local_day TEXT NOT NULL, value REAL, unit TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS samples_type_day ON samples(type, local_day);
CREATE TABLE IF NOT EXISTS daily (
  metric TEXT NOT NULL, local_day TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL,
  PRIMARY KEY (metric, local_day));
CREATE TABLE IF NOT EXISTS workouts (
  uuid TEXT PRIMARY KEY, activity TEXT NOT NULL, start_ts TEXT NOT NULL,
  end_ts TEXT NOT NULL, local_day TEXT NOT NULL, duration_s REAL NOT NULL,
  kcal REAL, distance_m REAL, avg_hr REAL, source TEXT);
CREATE INDEX IF NOT EXISTS workouts_day ON workouts(local_day);
CREATE TABLE IF NOT EXISTS lift_sessions (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT,
  local_day TEXT NOT NULL, notes TEXT);
CREATE INDEX IF NOT EXISTS lift_sessions_day ON lift_sessions(local_day);
CREATE TABLE IF NOT EXISTS lift_sets (
  session_id TEXT NOT NULL, exercise_order INTEGER NOT NULL, exercise_id TEXT,
  exercise TEXT NOT NULL, set_order INTEGER NOT NULL, kind TEXT NOT NULL,
  weight_kg REAL, reps INTEGER, entered TEXT,
  PRIMARY KEY (session_id, exercise_order, set_order));
CREATE INDEX IF NOT EXISTS lift_sets_exercise ON lift_sets(exercise_id);
CREATE TABLE IF NOT EXISTS sync_log (
  id INTEGER PRIMARY KEY, received_at TEXT DEFAULT CURRENT_TIMESTAMP, counts TEXT);
"""
COLS = {
    "samples": ("uuid", "type", "start_ts", "end_ts", "local_day", "value", "unit", "source"),
    "daily": ("metric", "local_day", "value", "unit"),
    "workouts": ("uuid", "activity", "start_ts", "end_ts", "local_day", "duration_s",
                 "kcal", "distance_m", "avg_hr", "source"),
}
KINDS = ("warmup", "normal", "drop", "failure")


def connect(readonly: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB}?mode=ro" if readonly else DB, uri=readonly, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def rows(sql: str, args: tuple = ()) -> list[dict]:
    with closing(connect(readonly=True)) as con:
        return [dict(r) for r in con.execute(sql, args)]


DB.parent.mkdir(parents=True, exist_ok=True)
with closing(connect()) as con:
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)


# Sign-in is either a one-user AWS Cognito pool (COGNITO_USER_POOL_ID set) or a GitHub OAuth app.
# Either way the provider only proves who someone is; OnlyMe decides that only you get in.
COMMON = dict(
    base_url=os.environ["PUBLIC_URL"],
    jwt_signing_key=os.environ["JWT_SIGNING_KEY"],
    allowed_client_redirect_uris=[
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost:*",  # Claude Code and local testing
    ],
)
if os.environ.get("COGNITO_USER_POOL_ID"):
    from fastmcp.server.auth.providers.aws import AWSCognitoProvider

    CLAIM, ALLOWED = "username", os.environ["ALLOWED_COGNITO_USERNAME"].lower()
    auth = AWSCognitoProvider(
        user_pool_id=os.environ["COGNITO_USER_POOL_ID"],
        aws_region=os.environ["COGNITO_REGION"],
        client_id=os.environ["COGNITO_CLIENT_ID"],
        client_secret=os.environ["COGNITO_CLIENT_SECRET"],
        **COMMON)
else:
    from fastmcp.server.auth.providers.github import GitHubProvider

    CLAIM, ALLOWED = "login", os.environ["ALLOWED_GITHUB_LOGIN"].lower()
    auth = GitHubProvider(
        client_id=os.environ["GITHUB_CLIENT_ID"],
        client_secret=os.environ["GITHUB_CLIENT_SECRET"],
        **COMMON)
if not ALLOWED:
    raise SystemExit("The allowed user must not be empty")


class OnlyMe(Middleware):
    """OAuth proves who someone is. This decides that only you get in."""

    async def on_message(self, context, call_next):
        token = get_access_token()
        who = str(token.claims.get(CLAIM) or "").lower() if token else ""
        if who != ALLOWED:
            raise ToolError("Not authorized")
        return await call_next(context)


# A "tell me when something changes" stream stays open for good, and the relay can only carry replies that end.
# The tools here never change, so there is nothing to tell.
fastmcp.settings.enable_subscriptions_listen = False
mcp = FastMCP("Personal Health", auth=auth, middleware=[OnlyMe()])


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request):
    return JSONResponse({"ok": True})


def text(value, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ValueError("expected text")
    return value


def number(value, kind: type | tuple = (int, float)):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, kind) or not 0 <= value < 1e6:
        raise ValueError("expected a number")
    return value


def list_of(value) -> list:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value


def store_lifts(con: sqlite3.Connection, lifts) -> int:
    """Upsert lifting sessions from the app's workout tracker. A session's sets are replaced whole."""
    for lift in list_of(lifts):
        sid = text(lift["id"])
        if not sid:
            raise ValueError("a session needs an id")
        start, end = text(lift["start_utc"]), text(lift.get("end_utc"), optional=True)
        datetime.fromisoformat(start)
        if end:
            datetime.fromisoformat(end)
        day = date.fromisoformat(text(lift["local_day"])).isoformat()
        sets = []
        for e, exercise in enumerate(list_of(lift.get("exercises", []))):
            for s, one in enumerate(list_of(exercise["sets"])):
                if one["kind"] not in KINDS:
                    raise ValueError("unknown set kind")
                sets.append((sid, e, text(exercise.get("exercise_id"), optional=True),
                             text(exercise["name"]), s, one["kind"], number(one.get("weight_kg")),
                             number(one.get("reps"), int), text(one.get("entered"), optional=True)))
        con.execute("INSERT OR REPLACE INTO lift_sessions (id, name, start_utc, end_utc, local_day, notes) "
                    "VALUES (?,?,?,?,?,?)",
                    (sid, text(lift["name"]), start, end, day, text(lift.get("notes"), optional=True)))
        con.execute("DELETE FROM lift_sets WHERE session_id=?", (sid,))
        con.executemany("INSERT INTO lift_sets VALUES (?,?,?,?,?,?,?,?,?)", sets)
    return len(lifts)


@mcp.custom_route("/ingest", methods=["POST"])
async def ingest(request: Request):
    given = request.headers.get("authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {INGEST_TOKEN}".encode()):
        return JSONResponse({"error": "unauthorized"}, 401)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return JSONResponse({"error": "too large"}, 413)
    try:
        payload = json.loads(body)
        counts = {}
        with closing(connect()) as con, con:  # one transaction: all or nothing
            if payload.get("reset") is True:  # the app changed how it names things and is re-sending all
                for table in (*COLS, "lift_sessions", "lift_sets"):
                    con.execute(f"DELETE FROM {table}")
            for table, cols in COLS.items():
                items = payload.get(table, [])
                marks = ",".join("?" * len(cols))
                con.executemany(
                    f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({marks})",
                    [tuple(i.get(c) for c in cols) for i in items])
                counts[table] = len(items)
            gone = [(u,) for u in payload.get("deleted", [])]
            con.executemany("DELETE FROM samples WHERE uuid=?", gone)
            con.executemany("DELETE FROM workouts WHERE uuid=?", gone)
            counts["deleted"] = len(gone)
            counts["lifts"] = store_lifts(con, payload.get("lifts", []))
            gone = [(text(u),) for u in list_of(payload.get("deleted_lifts", []))]
            con.executemany("DELETE FROM lift_sessions WHERE id=?", gone)
            con.executemany("DELETE FROM lift_sets WHERE session_id=?", gone)
            counts["deleted_lifts"] = len(gone)
            con.execute("INSERT INTO sync_log(counts) VALUES (?)", (json.dumps(counts),))
    except (ValueError, AttributeError, TypeError, LookupError, sqlite3.Error):
        return JSONResponse({"error": "bad payload"}, 400)
    return JSONResponse(counts)


def window(start: str, end: str) -> tuple[str, str]:
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise ToolError("Dates must be YYYY-MM-DD")
    if not timedelta(0) <= b - a <= timedelta(days=731):
        raise ToolError("Range must be 0 to 731 days, start before end")
    return a.isoformat(), b.isoformat()


READ = {"readOnlyHint": True}


@mcp.tool(annotations=READ)
def data_status() -> dict:
    """What data exists, under which names, its date range, and when the phone last synced.
    Call this first: the other tools take the metric and type names listed here. "lifts" counts the
    strength sessions logged in the app's workout tracker (see lifting_sessions)."""
    return {
        "last_sync_utc": rows("SELECT MAX(received_at) t FROM sync_log")[0]["t"],
        "samples": rows("SELECT type, unit, COUNT(*) n, MIN(local_day) first, MAX(local_day) last "
                        "FROM samples GROUP BY type, unit"),
        "daily": rows("SELECT metric, unit, MIN(local_day) first, MAX(local_day) last "
                      "FROM daily GROUP BY metric, unit"),
        "workouts": rows("SELECT COUNT(*) n, MIN(local_day) first, MAX(local_day) last FROM workouts"),
        "lifts": rows("SELECT COUNT(*) n, MIN(local_day) first, MAX(local_day) last FROM lift_sessions"),
    }


@mcp.tool(annotations=READ)
def daily_totals(metric: str, start: str, end: str) -> list[dict]:
    """One value per day for a metric from data_status's "daily" list. Dates YYYY-MM-DD.
    Cumulative metrics (step_count, active_energy_burned, dietary_*) are daily totals. Frequently
    measured ones come as three metrics: heart_rate_avg, heart_rate_min, heart_rate_max."""
    return rows("SELECT local_day, value, unit FROM daily WHERE metric=? "
                "AND local_day BETWEEN ? AND ? ORDER BY local_day", (metric, *window(start, end)))


@mcp.tool(annotations=READ)
def daily_stats(type: str, start: str, end: str) -> list[dict]:
    """Daily avg/min/max and count for a type from data_status's "samples" list, such as
    heart_rate_variability_sdnn, resting_heart_rate, vo2_max, body_mass or oxygen_saturation."""
    return rows("SELECT local_day, ROUND(AVG(value),2) avg, MIN(value) min, MAX(value) max, "
                "COUNT(*) n, unit FROM samples WHERE type=? AND local_day BETWEEN ? AND ? "
                "GROUP BY local_day, unit ORDER BY local_day", (type, *window(start, end)))


@mcp.tool(annotations=READ)
def samples(type: str, start: str, end: str, limit: int = 500) -> list[dict]:
    """Individual readings or events of one type, newest first, with exact times and source.
    Use for blood pressure, symptoms, mindful sessions, heart events and the like. For events
    the value is HealthKit's raw category value. At most 2000 rows."""
    return rows("SELECT type, start_ts, end_ts, local_day, value, unit, source FROM samples "
                "WHERE type=? AND local_day BETWEEN ? AND ? ORDER BY start_ts DESC LIMIT ?",
                (type, *window(start, end), max(1, min(int(limit), 2000))))


STAGES = ("sleep_core", "sleep_deep", "sleep_rem", "sleep_unspecified", "sleep_awake", "sleep_in_bed")


@mcp.tool(annotations=READ)
def sleep(start: str, end: str) -> list[dict]:
    """Sleep per wake-up day: hours asleep, hours per stage (core, deep, rem), hours awake and in
    bed, and when the night started and ended (UTC). Includes naps. Related nightly readings are in
    daily_stats: respiratory_rate, apple_sleeping_wrist_temperature, heart_rate_variability_sdnn."""
    out: dict[str, dict] = {}
    marks = ",".join("?" * len(STAGES))
    data = rows("SELECT local_day, type, start_ts, end_ts, julianday(start_ts) a, julianday(end_ts) b "
                f"FROM samples WHERE type IN ({marks}) AND local_day BETWEEN ? AND ? ORDER BY start_ts",
                (*STAGES, *window(start, end)))
    for r in data:
        day = out.setdefault(r["local_day"], {"asleep": [], "start": r["start_ts"], "end": r["end_ts"]})
        day.setdefault(r["type"], []).append((r["a"], r["b"]))
        day["end"] = max(day["end"], r["end_ts"])
        if r["type"] not in ("sleep_awake", "sleep_in_bed"):
            day["asleep"].append((r["a"], r["b"]))

    def hours(spans):  # merge overlaps so two sources never double count
        total, stop = 0.0, float("-inf")
        for a, b in sorted(spans):
            total += max(0.0, b - max(a, stop))
            stop = max(stop, b)
        return round(total * 24, 2)

    return [{"local_day": d, "asleep_h": hours(s["asleep"]), "start_utc": s["start"], "end_utc": s["end"],
             **{f"{k.removeprefix('sleep_')}_h": hours(v) for k, v in s.items() if k in STAGES}}
            for d, s in sorted(out.items())]


@mcp.tool(annotations=READ)
def workouts(start: str, end: str, activity: str | None = None) -> list[dict]:
    """Workouts with duration, distance, energy and average heart rate."""
    return rows("SELECT * FROM workouts WHERE local_day BETWEEN ? AND ? "
                "AND (? IS NULL OR activity=?) ORDER BY start_ts",
                (*window(start, end), activity, activity))

LIFT_SETS = ("SELECT s.id, s.name, s.start_utc, s.end_utc, s.local_day, s.notes, "
             "ROUND((julianday(s.end_utc) - julianday(s.start_utc)) * 1440, 1) duration_min, "
             "t.exercise_order, t.exercise_id, t.exercise, t.kind, t.weight_kg, t.reps, t.entered "
             "FROM lift_sessions s LEFT JOIN lift_sets t ON t.session_id = s.id ")


def one_rep_max(r: dict) -> float | None:
    """Epley estimate for a working set; None for warm-ups and sets without a weight or reps."""
    if r["kind"] == "warmup" or r["weight_kg"] is None or not r["reps"]:
        return None
    return round(r["weight_kg"] * (1 if r["reps"] == 1 else 1 + r["reps"] / 30), 1)


def lift_set(r: dict) -> dict:
    return {k: r[k] for k in ("kind", "weight_kg", "reps", "entered")}


@mcp.tool(annotations=READ)
def lifting_sessions(start: str, end: str) -> list[dict]:
    """Strength workouts logged in the app's workout tracker, by local day. Dates YYYY-MM-DD.
    Each has its duration in minutes, total volume in kg (weight x reps, warm-ups not counted) and
    its exercises in order with every set. Set kinds: warmup, normal, drop, failure. weight_kg is
    null for bodyweight sets; "entered" is the weight as typed, in the unit used that day."""
    out: dict[str, dict] = {}
    data = rows(LIFT_SETS + "WHERE s.local_day BETWEEN ? AND ? "
                "ORDER BY s.start_utc, s.id, t.exercise_order, t.set_order", window(start, end))
    for r in data:
        one = out.setdefault(r["id"], {
            **{k: r[k] for k in ("id", "name", "local_day", "start_utc", "end_utc", "duration_min", "notes")},
            "volume_kg": 0.0, "exercises": {}})
        if r["exercise_order"] is None:  # a session with no sets
            continue
        exercise = one["exercises"].setdefault(r["exercise_order"], {
            "exercise_id": r["exercise_id"], "exercise": r["exercise"], "sets": []})
        exercise["sets"].append(lift_set(r))
        if r["kind"] != "warmup":
            one["volume_kg"] += (r["weight_kg"] or 0) * (r["reps"] or 0)
    return [{**one, "volume_kg": round(one["volume_kg"], 1), "exercises": list(one["exercises"].values())}
            for one in out.values()]


@mcp.tool(annotations=READ)
def exercise_history(exercise: str, limit: int = 20) -> list[dict]:
    """The most recent sessions that include an exercise, newest first, to see progress over time.
    Matches any exercise whose name contains the text, ignoring case ("deadlift", "bench press").
    Each has its sets, the best set and its estimated one-rep max in kg (Epley; warm-ups not
    counted). Bodyweight sets have no estimate; their best set is the one with the most reps.
    At most 200 sessions."""
    if not exercise.strip():
        raise ToolError("Give part of an exercise name")
    limit = max(1, min(int(limit), 200))
    out: dict[tuple, dict] = {}
    data = rows(LIFT_SETS + "WHERE instr(lower(t.exercise), lower(?)) > 0 "
                "ORDER BY s.start_utc DESC, s.id, t.exercise_order, t.set_order", (exercise.strip(),))
    for r in data:
        key = (r["id"], r["exercise_order"])
        if key not in out and len(out) == limit:
            break
        one = out.setdefault(key, {
            "local_day": r["local_day"], "session_id": r["id"], "session": r["name"],
            "exercise_id": r["exercise_id"], "exercise": r["exercise"], "sets": [],
            "best_set": None, "est_1rm_kg": None})
        one["sets"].append(lift_set(r))
        if r["kind"] == "warmup":
            continue
        rank = (one_rep_max(r) or 0, r["reps"] or 0)
        if one["best_set"] is None or rank > one["rank"]:
            one.update(best_set=lift_set(r), est_1rm_kg=one_rep_max(r), rank=rank)
    return [{k: v for k, v in one.items() if k != "rank"} for one in out.values()]


@mcp.tool(annotations=READ)
def lifting_records() -> list[dict]:
    """Personal records for every exercise ever logged: heaviest weight, best estimated one-rep max
    (Epley), most reps in a set, how many sessions included it and when it was last done. Weights
    in kg, with the day each record was set. Warm-ups are not counted towards records."""
    out: dict[str, dict] = {}
    data = rows(LIFT_SETS + "WHERE t.session_id IS NOT NULL ORDER BY s.start_utc, t.exercise_order, t.set_order")
    for r in data:
        one = out.setdefault(r["exercise_id"] or r["exercise"], {
            "exercise": None, "exercise_id": r["exercise_id"], "heaviest_kg": None, "heaviest_day": None,
            "est_1rm_kg": None, "est_1rm_day": None, "most_reps": None, "sessions": set()})
        one["exercise"] = r["exercise"]  # the name it has now
        one["sessions"].add(r["id"])
        one["last_done"] = r["local_day"]
        if r["kind"] == "warmup":
            continue
        best = one_rep_max(r)
        if r["weight_kg"] is not None and r["reps"] and r["weight_kg"] > (one["heaviest_kg"] or -1):
            one.update(heaviest_kg=r["weight_kg"], heaviest_day=r["local_day"])
        if best is not None and best > (one["est_1rm_kg"] or -1):
            one.update(est_1rm_kg=best, est_1rm_day=r["local_day"])
        if r["reps"] and r["reps"] > (one["most_reps"] or 0):
            one["most_reps"] = r["reps"]
    return sorted(({**one, "sessions": len(one["sessions"])} for one in out.values()),
                  key=lambda one: one["exercise"].lower())


if __name__ == "__main__":
    # Without allowed_hosts, FastMCP answers 421 to anything arriving through the relay.
    # Stateless JSON replies, because the relay passes whole requests and replies, not streams.
    mcp.run(transport="http", host="127.0.0.1", port=int(os.environ.get("PORT", "8799")),
            stateless_http=True, json_response=True,
            allowed_hosts=[urlparse(os.environ["PUBLIC_URL"]).hostname])
