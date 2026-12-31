"""Price and odds history archive: Parquet files under data/history, written and read with DuckDB.

Every price the app downloads or records is copied here, so it never has to be downloaded again and nothing is
lost when the working database prunes it:
  kalshi_ticks       the engine's own Kalshi quotes every scan (the database keeps only 4 days of them)
  inplay_ticks       one-minute Kalshi candles around every game (in-game backtest); inplay_contracts: their results
  calib_obs          Kalshi prices at fixed horizons before kickoff (calibration study); calib_events: what was fetched
  odds_snapshots     every sportsbook price pulled from The Odds API; consensus: the de-vigged consensus lines
  kalshi, polymarket game-winner snapshots; polymarket_quotes: Polymarket quotes (the database keeps only the latest)

Layout: data/history/<table>/month=YYYY-MM/part_<uuid>.parquet (zstd). export() appends only rows not yet archived
(by an increasing id / time where the table has one, otherwise by comparing with the archive); compact() merges each
month's parts into one file without duplicates. restore() copies archived rows that the database lacks back into it,
so a new install or a rebuilt database starts with the whole history and the downloaders skip what is already there.

Query it directly:  history.connect().sql("FROM kalshi_ticks WHERE ticker LIKE 'KXNFLGAME-26DEC%'")
"""
import logging
import shutil
import threading
import uuid

import duckdb
import pyarrow as pa

from . import db
from .config import Config

log = logging.getLogger("nflbet.history")

MARKS = "history_marks"
_LOCK = threading.RLock()

# how = "id": append rows with a larger id (AUTOINCREMENT ids never repeat); "ts": rows with a later text timestamp;
# "diff": rows (all columns) not in the archive yet. month = SQL giving the YYYY-MM partition of a row.
ISO_MONTH = "substr({c}, 1, 7)"
TABLES = {
    "kalshi_ticks":      {"how": "ts", "col": "ts", "month": ISO_MONTH.format(c="ts"), "key": ("ts", "ticker")},
    "inplay_ticks":      {"how": "diff", "month": "strftime(to_timestamp(ts), '%Y-%m')", "key": ("ticker", "ts")},
    "inplay_contracts":  {"how": "diff", "month": ISO_MONTH.format(c="kickoff"), "key": ("ticker",)},
    "calib_obs":         {"how": "diff", "month": ISO_MONTH.format(c="kickoff"), "key": ("ticker", "horizon")},
    "calib_events":      {"how": "diff", "month": ISO_MONTH.format(c="ts"), "key": ("event",)},
    "odds_snapshots":    {"how": "id", "col": "id", "month": ISO_MONTH.format(c="fetched_at"), "key": ("id",)},
    "consensus":         {"how": "id", "col": "id", "month": ISO_MONTH.format(c="fetched_at"), "key": ("id",)},
    "kalshi":            {"how": "id", "col": "id", "month": ISO_MONTH.format(c="fetched_at"), "key": ("id",)},
    "polymarket":        {"how": "id", "col": "id", "month": ISO_MONTH.format(c="fetched_at"), "key": ("id",)},
    "polymarket_quotes": {"how": "diff", "month": ISO_MONTH.format(c="fetched_at"),
                          "key": ("game_id", "fetched_at", "kind", "team", "strike")},
}
# copied back into the database when it lacks them (kalshi_ticks and polymarket_quotes stay archive-only: the
# database keeps just the latest of those on purpose)
RESTORE = ("inplay_contracts", "inplay_ticks", "calib_obs", "calib_events", "odds_snapshots", "consensus", "kalshi",
           "polymarket")
ARROW = {"INTEGER": pa.int64(), "REAL": pa.float64(), "TEXT": pa.string()}


def root():
    """data/history next to the database (tests that move the database move the archive with it)."""
    return Config.DB_PATH.parent / "history"


def _dir(table):
    return root() / table


def _files(table):
    d = _dir(table)
    return sorted(d.glob("month=*/*.parquet")) if d.exists() else []


def _glob(table):
    return (_dir(table) / "month=*" / "*.parquet").as_posix()


def _columns(table):
    """[(name, arrow type)] from the SQLite declaration; None if the table does not exist."""
    cols = db.query(f"PRAGMA table_info({table})")
    if not cols:
        return None
    return [(c["name"], ARROW.get((c["type"] or "TEXT").split("(")[0].upper(), pa.string())) for c in cols]


def _arrow(table, where="", params=()):
    """Rows of a SQLite table as an Arrow table with fixed column types (so every Parquet part has the same schema)."""
    cols = _columns(table)
    if cols is None:
        return None
    names = [n for n, _ in cols]
    with db.connect() as cx:
        rows = cx.execute(f"SELECT {', '.join(names)} FROM {table} {where}", params).fetchall()
    data = list(zip(*rows)) if rows else [[] for _ in names]
    return pa.table({n: pa.array(list(v), type=t) for (n, t), v in zip(cols, data)})


def _archived(con, table, cols):
    """Register the archive of a table as view `arch` (False when there is none yet)."""
    if not _files(table):
        return False
    sel = ", ".join(cols)
    con.execute(f"CREATE OR REPLACE TEMP VIEW arch AS SELECT {sel} FROM read_parquet('{_glob(table)}', "
                f"hive_partitioning=false, union_by_name=true)")
    return True


def _write(con, table, rel_sql):
    """Append the rows of `rel_sql` (registered relation name or query) as new parts, one per month. -> row count."""
    spec = TABLES[table]
    n = con.execute(f"SELECT count(*) FROM ({rel_sql})").fetchone()[0]
    if not n:
        return 0
    _dir(table).mkdir(parents=True, exist_ok=True)
    con.execute(f"""COPY (SELECT *, coalesce({spec['month']}, 'unknown') AS month FROM ({rel_sql}))
                    TO '{_dir(table).as_posix()}' (FORMAT parquet, COMPRESSION zstd, PARTITION_BY (month),
                    APPEND, FILENAME_PATTERN 'part_{{uuid}}')""")
    return n


def export_table(table):
    """Archive the rows of one table that are not archived yet. -> rows written."""
    spec = TABLES[table]
    marks = db.get_meta(MARKS) or {}
    cols = _columns(table)
    if cols is None:
        return 0
    names = [n for n, _ in cols]
    con = duckdb.connect()
    try:
        if spec["how"] in ("id", "ts"):
            mark = marks.get(table)
            new = _arrow(table, f"WHERE {spec['col']} > ? ORDER BY {spec['col']}", (mark,)) if mark is not None \
                else _arrow(table, f"ORDER BY {spec['col']}")
            con.register("new_rows", new)
            n = _write(con, table, "SELECT * FROM new_rows")
            if n:
                marks[table] = con.execute(f"SELECT max({spec['col']}) FROM new_rows").fetchone()[0]
        else:
            cur = _arrow(table)
            con.register("cur", cur)
            sel = ", ".join(names)
            if _archived(con, table, names):
                n = _write(con, table, f"SELECT {sel} FROM cur EXCEPT SELECT {sel} FROM arch")
            else:
                n = _write(con, table, f"SELECT DISTINCT {sel} FROM cur")
    finally:
        con.close()
    if n:
        marks.setdefault("_rows", {})[table] = marks.get("_rows", {}).get(table, 0) + n
        db.set_meta(MARKS, marks)
    return n


def export_all():
    """Archive every table's new rows. -> {table: rows written}. Safe to call often; one run at a time."""
    if not _LOCK.acquire(blocking=False):
        return {}
    try:
        out = {}
        for t in TABLES:
            try:
                out[t] = export_table(t)
            except Exception:  # noqa: BLE001 - one table failing must not stop the rest
                log.exception("history export failed for %s", t)
                out[t] = None
        if any(out.values()):
            log.info("history archived: %s", {k: v for k, v in out.items() if v})
        return out
    finally:
        _LOCK.release()


def compact(min_files=2):
    """Merge each month's parts into one deduplicated file. -> {table: parts merged}."""
    with _LOCK:
        out = {}
        for table in TABLES:
            d = _dir(table)
            if not d.exists():
                continue
            merged = 0
            for month in sorted(p for p in d.glob("month=*") if p.is_dir()):
                parts = sorted(month.glob("*.parquet"))
                if len(parts) < min_files:
                    continue
                tmp = month / f".compact_{uuid.uuid4().hex}.tmp"
                con = duckdb.connect()
                try:
                    src = ", ".join(f"'{p.as_posix()}'" for p in parts)
                    con.execute(f"COPY (SELECT DISTINCT * FROM read_parquet([{src}], union_by_name=true)) "
                                f"TO '{tmp.as_posix()}' (FORMAT parquet, COMPRESSION zstd)")
                finally:
                    con.close()
                final = month / f"part_{uuid.uuid4()}.parquet"
                shutil.move(str(tmp), str(final))
                for p in parts:
                    p.unlink()
                merged += len(parts)
            if merged:
                out[table] = merged
        return out


def mark(table):
    """Latest archived id / time of an append-only table (None before its first export)."""
    return (db.get_meta(MARKS) or {}).get(table)


def restore(tables=RESTORE):
    """Copy archived rows the database lacks back into it (INSERT OR IGNORE). -> {table: rows added}."""
    out = {}
    with _LOCK:
        for table in tables:
            cols = _columns(table)
            if cols is None or not _files(table):
                continue
            names = [n for n, _ in cols]
            key = ", ".join(TABLES[table]["key"])
            con = duckdb.connect()
            try:
                if not _archived(con, table, names):
                    continue
                have = db.query_one(f"SELECT count(*) n FROM (SELECT DISTINCT {key} FROM {table})")["n"]
                arch = con.execute(f"SELECT count(*) FROM (SELECT DISTINCT {key} FROM arch)").fetchone()[0]
                if arch <= have:
                    continue
                rows = con.execute(f"SELECT DISTINCT {', '.join(names)} FROM arch").fetchall()
            finally:
                con.close()
            before = db.query_one(f"SELECT count(*) n FROM {table}")["n"]
            with db.connect() as cx:
                cx.executemany(f"INSERT OR IGNORE INTO {table}({', '.join(names)}) "
                               f"VALUES({', '.join('?' * len(names))})", rows)
            out[table] = db.query_one(f"SELECT count(*) n FROM {table}")["n"] - before
        if any(out.values()):
            log.info("history restored: %s", {k: v for k, v in out.items() if v})
    return out


def connect():
    """In-memory DuckDB connection with one view per archived table (read-only use; close it when done)."""
    con = duckdb.connect()
    for table in TABLES:
        if _files(table):
            con.execute(f"CREATE VIEW {table} AS SELECT * EXCLUDE (month) FROM read_parquet('{_glob(table)}', "
                        f"hive_partitioning=true, union_by_name=true)")
    return con


def summary():
    """Per table: files, rows, first and last month, size on disk."""
    out = []
    con = connect()
    try:
        for table in TABLES:
            files = _files(table)
            if not files:
                out.append({"table": table, "files": 0, "rows": 0, "months": None, "mb": 0.0})
                continue
            n = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            months = sorted({p.parent.name.split("=", 1)[1] for p in files})
            out.append({"table": table, "files": len(files), "rows": n, "months": (months[0], months[-1]),
                        "mb": sum(p.stat().st_size for p in files) / 1e6})
    finally:
        con.close()
    return out
