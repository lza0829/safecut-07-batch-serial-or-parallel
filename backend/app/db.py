from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from app.config import DB_PATH

SCHEMA = '''
CREATE TABLE IF NOT EXISTS axes (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  pos REAL NOT NULL,
  soft_min REAL NOT NULL,
  soft_max REAL NOT NULL,
  vel_limit REAL NOT NULL,
  state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commands (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  axis_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  target REAL,
  speed REAL,
  status TEXT NOT NULL,
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS segments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  axis_id TEXT NOT NULL,
  waypoints TEXT NOT NULL,
  status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS policy (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  soft_limit TEXT NOT NULL,
  speed_cap TEXT NOT NULL,
  estop_clears_queue INTEGER NOT NULL,
  require_interlock INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS estop (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  engaged INTEGER NOT NULL,
  reason TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS interlocks (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  closed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS half_cut (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command_id INTEGER,
  phase TEXT NOT NULL,
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL DEFAULT (datetime('now')),
  kind TEXT NOT NULL,
  detail TEXT NOT NULL
);
-- 多轴编排唯一权威口：同一时刻只允许一种编排档（serial 串行 / parallel 并行）。
-- 只有多轴编排页的编排口可以写这张表；发波只快照当前档，不接受请求里带档。
CREATE TABLE IF NOT EXISTS orchestration (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  mode TEXT NOT NULL CHECK (mode IN ('serial','parallel')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_by TEXT NOT NULL DEFAULT ''
);
-- 一波 dual-wave-jia：肩转 J1 与肘折 J2 各一笔，两笔靠 wave_id 同属一波。
CREATE TABLE IF NOT EXISTS waves (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL,
  mode TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at TEXT,
  before_j1 REAL,
  before_j2 REAL,
  before_j3 REAL,
  targets TEXT NOT NULL DEFAULT '{}',
  overlap INTEGER NOT NULL DEFAULT 0,
  overlap_seconds REAL NOT NULL DEFAULT 0,
  completion_order TEXT NOT NULL DEFAULT '',
  after_j1 REAL,
  after_j2 REAL,
  after_j3 REAL,
  note TEXT NOT NULL DEFAULT ''
);
'''

# 旧快照库的增量列：新库由上面的 CREATE 建表时不含这些列，统一走迁移补齐。
_COMMAND_EXTRA_COLUMNS = [
    ("wave_id", "INTEGER"),
    ("wave_seq", "INTEGER"),
    ("started_at", "TEXT"),
    ("finished_at", "TEXT"),
    ("move_ms", "INTEGER"),
]
_EVENT_EXTRA_COLUMNS = [
    ("wave_id", "INTEGER"),
]
_WAVE_EXTRA_COLUMNS = [
    ("after_j1", "REAL"),
    ("after_j2", "REAL"),
    ("after_j3", "REAL"),
]


def _migrate(con: sqlite3.Connection) -> None:
    cmd_cols = {r["name"] for r in con.execute("PRAGMA table_info(commands)").fetchall()}
    for name, decl in _COMMAND_EXTRA_COLUMNS:
        if name not in cmd_cols:
            con.execute(f"ALTER TABLE commands ADD COLUMN {name} {decl}")
    evt_cols = {r["name"] for r in con.execute("PRAGMA table_info(events)").fetchall()}
    for name, decl in _EVENT_EXTRA_COLUMNS:
        if name not in evt_cols:
            con.execute(f"ALTER TABLE events ADD COLUMN {name} {decl}")
    wave_cols = {r["name"] for r in con.execute("PRAGMA table_info(waves)").fetchall()}
    for name, decl in _WAVE_EXTRA_COLUMNS:
        if name not in wave_cols:
            con.execute(f"ALTER TABLE waves ADD COLUMN {name} {decl}")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=8.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=8000")
    # WAL：编排工人高频写轴位时，页面/验收的读轮询不被写提交阻塞；
    # synchronous=NORMAL 在 WAL 下足够安全且大幅降低提交 fsync 代价。
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass
    con.executescript(SCHEMA)
    _migrate(con)
    return con


@contextmanager
def db():
    con = connect()
    try:
        yield con
        con.commit()
    finally:
        con.close()


def rows(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def one(con, sql, args=()):
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


def log(con, kind: str, detail: str, wave_id: int | None = None, at: str | None = None) -> None:
    if at is not None:
        con.execute(
            "INSERT INTO events(at, kind, detail, wave_id) VALUES (?,?,?,?)",
            (at, kind, detail, wave_id),
        )
    else:
        con.execute(
            "INSERT INTO events(kind, detail, wave_id) VALUES (?,?,?)",
            (kind, detail, wave_id),
        )
