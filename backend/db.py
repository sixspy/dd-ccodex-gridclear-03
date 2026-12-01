"""SQLite 持久层：电力现货出清台。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from models import PRODUCT, SKELETON, STUB_MODULES, TABLES

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DB_PATH = DATA / "gridclear.db"
FIXTURES = ROOT / "fixtures"
FRONTEND = ROOT / "frontend"

PRODUCT_META: dict[str, Any] = {
    "product": PRODUCT,
    "skeleton": SKELETON,
    "tables": TABLES,
    "stubs": STUB_MODULES,
}


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def sha_password(password: str) -> str:
    import hashlib

    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def now_iso() -> str:
    from datetime import datetime

    return datetime.now().isoformat(timespec="seconds")


def begin_immediate(conn: sqlite3.Connection) -> None:
    """开启写事务（RESERVED 锁），让「读—判—写」在并发下串行。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


@contextmanager
def consistent_read(conn: sqlite3.Connection):
    """把多条 SELECT 收进同一读事务：闸态与边际价须同批，不得跨批拼接。"""
    started = False
    if not conn.in_transaction:
        conn.execute("BEGIN")
        started = True
    try:
        yield conn
    finally:
        if started and conn.in_transaction:
            conn.rollback()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY,
  password_sha TEXT NOT NULL,
  role TEXT NOT NULL,
  display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_days(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT UNIQUE NOT NULL,
  market_status TEXT NOT NULL,
  bid_deadline TEXT NOT NULL,
  remark TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_periods(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  market_day_id INTEGER NOT NULL,
  period_code TEXT NOT NULL,
  hour_start TEXT NOT NULL,
  hour_end TEXT NOT NULL,
  demand_mwh REAL NOT NULL DEFAULT 0,
  gate_state TEXT NOT NULL DEFAULT 'open',
  UNIQUE(market_day_id, period_code),
  FOREIGN KEY(market_day_id) REFERENCES market_days(id)
);

CREATE TABLE IF NOT EXISTS participants(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  participant_key TEXT UNIQUE NOT NULL,
  participant_name TEXT NOT NULL,
  category TEXT NOT NULL,
  status TEXT NOT NULL,
  contact TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generating_units(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  unit_code TEXT UNIQUE NOT NULL,
  unit_name TEXT NOT NULL,
  owner_key TEXT NOT NULL,
  fuel_type TEXT NOT NULL,
  rated_mw REAL NOT NULL,
  min_output_mw REAL NOT NULL,
  status TEXT NOT NULL,
  grid_node TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(owner_key) REFERENCES participants(participant_key)
);

CREATE TABLE IF NOT EXISTS bid_segments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  unit_code TEXT NOT NULL,
  segment_no INTEGER NOT NULL,
  price_yuan_mwh REAL NOT NULL,
  quantity_mwh REAL NOT NULL,
  bid_status TEXT NOT NULL DEFAULT 'submitted',
  submitted_by TEXT NOT NULL,
  submitted_at TEXT NOT NULL,
  UNIQUE(period_id, unit_code, segment_no),
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id),
  FOREIGN KEY(unit_code) REFERENCES generating_units(unit_code)
);

CREATE TABLE IF NOT EXISTS gate_states(
  period_id INTEGER PRIMARY KEY,
  state TEXT NOT NULL,
  closed_by TEXT,
  closed_at TEXT,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS clearing_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  run_mode TEXT NOT NULL,
  marginal_price REAL,
  total_cleared_mwh REAL,
  runner TEXT NOT NULL,
  created_at TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  gate_stamp TEXT,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS clearing_snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  period_id INTEGER NOT NULL,
  snapshot_status TEXT NOT NULL,
  sealed_at TEXT,
  sealed_by TEXT,
  marginal_price REAL NOT NULL,
  total_cleared_mwh REAL NOT NULL,
  detail_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(run_id) REFERENCES clearing_runs(id),
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS settlement_entries(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  unit_code TEXT NOT NULL,
  energy_mwh REAL NOT NULL,
  price_yuan_mwh REAL NOT NULL,
  amount_yuan REAL NOT NULL,
  entry_kind TEXT NOT NULL,
  snapshot_id INTEGER,
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id),
  FOREIGN KEY(snapshot_id) REFERENCES clearing_snapshots(id)
);

CREATE TABLE IF NOT EXISTS congestion_locks(
  period_id INTEGER PRIMARY KEY,
  locked INTEGER NOT NULL DEFAULT 0,
  locked_by TEXT,
  locked_at TEXT,
  remark TEXT,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS imbalance_assessments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period_id INTEGER NOT NULL,
  assessed_mwh REAL NOT NULL,
  penalty_yuan REAL NOT NULL,
  assessment_kind TEXT NOT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  FOREIGN KEY(period_id) REFERENCES delivery_periods(id)
);

CREATE TABLE IF NOT EXISTS audit_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT,
  detail_json TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT NOT NULL,
  row_id INTEGER NOT NULL,
  field_name TEXT NOT NULL,
  old_value TEXT,
  new_value TEXT,
  changed_by TEXT NOT NULL,
  changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS row_locks(
  lock_key TEXT PRIMARY KEY,
  holder TEXT NOT NULL,
  acquired_at TEXT NOT NULL,
  ttl_seconds INTEGER NOT NULL DEFAULT 300
);
"""


def write_audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    target: str,
    payload: dict | None = None,
) -> None:
    conn.execute(
        """INSERT INTO audit_logs(actor,action,target,detail_json,created_at)
           VALUES (?,?,?,?,?)""",
        (
            actor,
            action,
            target,
            json.dumps(payload or {}, ensure_ascii=False),
            now_iso(),
        ),
    )


def write_history(
    conn: sqlite3.Connection,
    table: str,
    row_id: int,
    field: str,
    old: Any,
    new: Any,
    actor: str,
) -> None:
    conn.execute(
        """INSERT INTO change_history(table_name,row_id,field_name,old_value,new_value,changed_by,changed_at)
           VALUES (?,?,?,?,?,?,?)""",
        (table, row_id, field, str(old), str(new), actor, now_iso()),
    )


def _load_json(name: str) -> list | dict:
    path = FIXTURES / name
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def seed_users(conn: sqlite3.Connection) -> None:
    seeds = (
        ("dispatcher", "grid123", "dispatcher", "出清调度席"),
        ("trader", "bid123", "trader", "申报值班"),
        ("viewer", "view123", "viewer", "只读监察"),
    )
    for username, password, role, display in seeds:
        conn.execute(
            """INSERT OR IGNORE INTO users(username,password_sha,role,display_name)
               VALUES (?,?,?,?)""",
            (username, sha_password(password), role, display),
        )


def seed_market(conn: sqlite3.Connection) -> None:
    days = _load_json("market_days.json")
    for row in days:
        exists = conn.execute(
            "SELECT id FROM market_days WHERE trade_date=?", (row["trade_date"],)
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO market_days(trade_date,market_status,bid_deadline,remark,created_at)
               VALUES (?,?,?,?,?)""",
            (
                row["trade_date"],
                row.get("market_status", "申报中"),
                row["bid_deadline"],
                row.get("remark", ""),
                row.get("created_at", now_iso()),
            ),
        )
    periods = _load_json("delivery_periods.json")
    for row in periods:
        md = conn.execute(
            "SELECT id FROM market_days WHERE trade_date=?", (row["trade_date"],)
        ).fetchone()
        if not md:
            continue
        exists = conn.execute(
            "SELECT id FROM delivery_periods WHERE market_day_id=? AND period_code=?",
            (md["id"], row["period_code"]),
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO delivery_periods(market_day_id,period_code,hour_start,hour_end,demand_mwh,gate_state)
               VALUES (?,?,?,?,?,?)""",
            (
                md["id"],
                row["period_code"],
                row["hour_start"],
                row["hour_end"],
                float(row.get("demand_mwh", 0)),
                row.get("gate_state", "open"),
            ),
        )


def seed_participants_and_units(conn: sqlite3.Connection) -> None:
    for row in _load_json("participants.json"):
        conn.execute(
            """INSERT OR IGNORE INTO participants(participant_key,participant_name,category,status,contact,created_at)
               VALUES (?,?,?,?,?,?)""",
            (
                row["participant_key"],
                row["participant_name"],
                row["category"],
                row.get("status", "在册"),
                row.get("contact", ""),
                row.get("created_at", now_iso()),
            ),
        )
    for row in _load_json("generating_units.json"):
        conn.execute(
            """INSERT OR IGNORE INTO generating_units(unit_code,unit_name,owner_key,fuel_type,rated_mw,min_output_mw,status,grid_node,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                row["unit_code"],
                row["unit_name"],
                row["owner_key"],
                row["fuel_type"],
                float(row["rated_mw"]),
                float(row["min_output_mw"]),
                row.get("status", "运行"),
                row["grid_node"],
                row.get("created_at", now_iso()),
            ),
        )


def seed_bids(conn: sqlite3.Connection) -> None:
    for row in _load_json("bid_segments.json"):
        per = conn.execute(
            """SELECT dp.id FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE md.trade_date=? AND dp.period_code=?""",
            (row["trade_date"], row["period_code"]),
        ).fetchone()
        if not per:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                per["id"],
                row["unit_code"],
                int(row["segment_no"]),
                float(row["price_yuan_mwh"]),
                float(row["quantity_mwh"]),
                row.get("bid_status", "submitted"),
                row.get("submitted_by", "trader"),
                row.get("submitted_at", now_iso()),
            ),
        )


def seed_gate_rows(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT id, gate_state FROM delivery_periods ORDER BY id"
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT OR IGNORE INTO gate_states(period_id,state) VALUES (?,?)",
            (r["id"], r["gate_state"]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO congestion_locks(period_id,locked) VALUES (?,0)",
            (r["id"],),
        )


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        seed_users(conn)
        seed_market(conn)
        seed_participants_and_units(conn)
        seed_bids(conn)
        seed_gate_rows(conn)
        conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """轻量列迁移：旧库补 gate_stamp 列，保证出清跑次与闸态可对账。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(clearing_runs)")}
    if "gate_stamp" not in cols:
        conn.execute("ALTER TABLE clearing_runs ADD COLUMN gate_stamp TEXT")


def dashboard_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "market_days": conn.execute("SELECT COUNT(*) c FROM market_days").fetchone()["c"],
        "periods": conn.execute("SELECT COUNT(*) c FROM delivery_periods").fetchone()["c"],
        "units": conn.execute("SELECT COUNT(*) c FROM generating_units").fetchone()["c"],
        "bids": conn.execute("SELECT COUNT(*) c FROM bid_segments").fetchone()["c"],
        "clearings": conn.execute("SELECT COUNT(*) c FROM clearing_runs").fetchone()["c"],
        "snapshots": conn.execute("SELECT COUNT(*) c FROM clearing_snapshots").fetchone()["c"],
        "settlements_formal": conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE entry_kind='formal'"
        ).fetchone()["c"],
        "meta": PRODUCT_META,
    }


def period_by_id(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM delivery_periods WHERE id=?", (period_id,)
    ).fetchone()


def latest_snapshot_for_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM clearing_snapshots WHERE period_id=?
           ORDER BY id DESC LIMIT 1""",
        (period_id,),
    ).fetchone()


def sealed_snapshot_for_period(conn: sqlite3.Connection, period_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM clearing_snapshots WHERE period_id=? AND snapshot_status='sealed'
           ORDER BY id DESC LIMIT 1""",
        (period_id,),
    ).fetchone()


GATE_CLEAR_LOCK = "关闸出清互斥"


def gate_lock_key(period_id: int) -> str:
    """互斥位对外仍叫「关闸出清互斥」，内部按交割时段分键，免跨时段误锁。"""
    return f"{GATE_CLEAR_LOCK}:{period_id}"


def gate_snapshot(conn: sqlite3.Connection, period_id: int) -> dict[str, Any]:
    """两源闸态同批复核：delivery_periods 与 gate_states 均须 closed 才算关闸。

    任一侧单独 closed 即视为闸态冲突（conflict），有效闸态回落为 open，
    避免单一来源把闸开染成已关假绿、也避免正式出清被单源放行。
    """
    per = conn.execute(
        "SELECT gate_state FROM delivery_periods WHERE id=?", (period_id,)
    ).fetchone()
    row = conn.execute(
        "SELECT state, closed_by, closed_at FROM gate_states WHERE period_id=?",
        (period_id,),
    ).fetchone()
    per_state = (per["gate_state"] if per else "open") or "open"
    # 缺 gate_states 行时按交割时段源推定，保持读取端点只读
    gate_state = (row["state"] if row else per_state) or "open"
    per_closed = per_state == "closed"
    gate_closed = gate_state == "closed"
    conflict = per_closed != gate_closed
    closed = per_closed and gate_closed
    return {
        "state": "closed" if closed else "open",
        "conflict": conflict,
        "delivery_periods": per_state,
        "gate_states": gate_state,
        "closed_at": row["closed_at"] if (row and closed) else None,
        "closed_by": row["closed_by"] if (row and closed) else None,
    }


def gate_stamp(conn: sqlite3.Connection, period_id: int) -> str | None:
    """闸戳指纹：关闸人 + 关闸时刻，用于正式跑次与关闸同批对账。

    只有两源同批复核确认关闸才给戳；冲突或开闸一律无戳，防闸开跑次带戳。
    """
    snap = gate_snapshot(conn, period_id)
    if snap["state"] != "closed" or snap["conflict"] or not snap["closed_at"]:
        return None
    return f"{snap['closed_by'] or '?'}@{snap['closed_at']}"


def gate_is_closed(conn: sqlite3.Connection, period_id: int) -> bool:
    snap = gate_snapshot(conn, period_id)
    return snap["state"] == "closed" and not snap["conflict"]


def _lock_expired(row) -> bool:
    from datetime import datetime, timedelta

    if not row or not row["acquired_at"]:
        return True
    try:
        acquired = datetime.fromisoformat(row["acquired_at"])
    except ValueError:
        return True
    return datetime.now() > acquired + timedelta(seconds=int(row["ttl_seconds"] or 0))


def try_claim_lock(
    conn: sqlite3.Connection,
    lock_key: str,
    holder: str,
    ttl_seconds: int = 300,
    *,
    exclusive: bool = False,
) -> bool:
    """在调用方已开启的事务内原子占锁；占不到返回 False，不抛异常。

    调用方须先执行 BEGIN IMMEDIATE，使「查—占」在同一写事务内串行。
    exclusive=True 时同一持有人也不可重入（正式出清位一次性占用）；
    过期锁可被接管，避免互斥位永久卡死。
    """
    row = conn.execute(
        "SELECT holder, acquired_at, ttl_seconds FROM row_locks WHERE lock_key=?",
        (lock_key,),
    ).fetchone()
    if row and not _lock_expired(row) and (exclusive or row["holder"] != holder):
        return False
    conn.execute(
        """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
           VALUES (?,?,?,?)
           ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
             acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
        (lock_key, holder, now_iso(), ttl_seconds),
    )
    return True


def release_lock(conn: sqlite3.Connection, lock_key: str, holder: str) -> bool:
    row = conn.execute(
        "SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)
    ).fetchone()
    if not row or row["holder"] != holder:
        return False
    conn.execute("DELETE FROM row_locks WHERE lock_key=?", (lock_key,))
    return True


def lock_holder(conn: sqlite3.Connection, lock_key: str) -> str | None:
    row = conn.execute(
        "SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)
    ).fetchone()
    return row["holder"] if row else None


def congestion_is_locked(conn: sqlite3.Connection, period_id: int) -> bool:
    row = conn.execute(
        "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
    ).fetchone()
    return bool(row and row["locked"] == 1)