import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).parent


def _data_dir():
    if os.environ.get("PAPERTRADER_DATA"):
        return Path(os.environ["PAPERTRADER_DATA"])
    if getattr(sys, "frozen", False):  # the installed app's own folder is read-only
        return Path(os.environ["LOCALAPPDATA"]) / "PaperTrader"
    return ROOT.parent / "data"


DATA_DIR = _data_dir()
DB_PATH = DATA_DIR / "papertrader.db"


def connect():
    # autocommit mode: writes open their transaction explicitly in tx()
    conn = sqlite3.connect(DB_PATH, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def tx():
    """All-or-nothing write. BEGIN IMMEDIATE takes the write lock before anything is read,
    so two orders can never both see the same cash."""
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def query(sql, params=()):
    with closing(connect()) as conn:
        return [dict(row) for row in conn.execute(sql, params)]


# schema.sql is version 1; each step here moves a database up one version, so installed copies keep their data
UPGRADES = [
    """
    -- splits Yahoo marked on the first day at the new price, and when held shares and open orders moved with them
    CREATE TABLE splits (
        symbol TEXT NOT NULL,
        ts INTEGER NOT NULL, -- start of that day
        ratio REAL NOT NULL CHECK (ratio > 0), -- new shares per old one: 10 for 10-for-1, 0.1 for 1-for-10
        applied_at INTEGER,
        PRIMARY KEY (symbol, ts)
    ) WITHOUT ROWID;
    -- what each split did to a portfolio; the ledger holds whole shares, so a leftover fraction is paid in cash
    CREATE TABLE split_changes (
        account_id INTEGER NOT NULL REFERENCES accounts (id),
        symbol TEXT NOT NULL,
        ts INTEGER NOT NULL,
        ratio REAL NOT NULL,
        shares_before INTEGER NOT NULL,
        shares_after INTEGER NOT NULL,
        cash_cents INTEGER NOT NULL CHECK (cash_cents >= 0),
        PRIMARY KEY (account_id, symbol, ts)
    ) WITHOUT ROWID;
    PRAGMA user_version = 2;
    """,
    """
    -- what slippage cost each fill, for the trader's report card (fills from before this step show 0)
    ALTER TABLE trades ADD COLUMN slippage_cents INTEGER NOT NULL DEFAULT 0 CHECK (slippage_cents >= 0);
    PRAGMA user_version = 3;
    """,
    """
    -- a replay is a portfolio that trades one symbol's past a day at a time; replay_at is its clock, the latest
    -- daily bar it can see. Live portfolios have neither, and their names stay unique among themselves.
    ALTER TABLE accounts ADD COLUMN replay_symbol TEXT;
    ALTER TABLE accounts ADD COLUMN replay_at INTEGER;
    DROP INDEX account_name;
    CREATE UNIQUE INDEX account_name ON accounts (name) WHERE archived_at IS NULL AND replay_at IS NULL;
    PRAGMA user_version = 4;
    """,
    """
    -- the move reading shown live: how likely the next bar moves more than usual (usual = the median size of the
    -- last 60 moves, as a share of the price), kept like signals so its live record can't be rewritten
    CREATE TABLE move_signals (
        symbol TEXT NOT NULL,
        interval TEXT NOT NULL,
        ts INTEGER NOT NULL,
        usual REAL NOT NULL,
        p_big REAL NOT NULL CHECK (p_big BETWEEN 0 AND 1),
        model_id INTEGER NOT NULL REFERENCES models (id),
        PRIMARY KEY (symbol, interval, ts)
    ) WITHOUT ROWID;
    PRAGMA user_version = 5;
    """,
    """
    -- short selling: a position can go below zero shares, and its basis is then minus what the sales brought in.
    -- SQLite can't change a CHECK, so the table is copied into a new one.
    CREATE TABLE positions_new (
        account_id INTEGER NOT NULL REFERENCES accounts (id),
        symbol TEXT NOT NULL,
        shares INTEGER NOT NULL,
        cost_basis_cents INTEGER NOT NULL,
        PRIMARY KEY (account_id, symbol),
        CHECK (shares > 0 AND cost_basis_cents >= 0 OR shares < 0 AND cost_basis_cents < 0)
    );
    INSERT INTO positions_new SELECT account_id, symbol, shares, cost_basis_cents FROM positions;
    DROP TABLE positions;
    ALTER TABLE positions_new RENAME TO positions;
    -- a sell that may open or add to a short; a plain sell only sells shares held
    ALTER TABLE orders ADD COLUMN short INTEGER NOT NULL DEFAULT 0 CHECK (short IN (0, 1));
    PRAGMA user_version = 6;
    """,
    """
    -- cash dividends Yahoo marks on the ex-date (the first day a buyer no longer gets them); amount_micro is dollars
    -- per share in millionths, since a dividend isn't a whole number of cents
    CREATE TABLE dividends (
        symbol TEXT NOT NULL,
        ts INTEGER NOT NULL, -- start of the ex-date
        amount_micro INTEGER NOT NULL CHECK (amount_micro > 0),
        applied_at INTEGER,
        PRIMARY KEY (symbol, ts)
    ) WITHOUT ROWID;
    -- what each dividend did to a portfolio: shares is negative for a short, which owes it; unpaid_cents is what
    -- a short owed beyond its cash
    CREATE TABLE dividend_changes (
        account_id INTEGER NOT NULL REFERENCES accounts (id),
        symbol TEXT NOT NULL,
        ts INTEGER NOT NULL,
        shares INTEGER NOT NULL CHECK (shares != 0),
        amount_micro INTEGER NOT NULL,
        cash_cents INTEGER NOT NULL,
        unpaid_cents INTEGER NOT NULL CHECK (unpaid_cents >= 0),
        PRIMARY KEY (account_id, symbol, ts)
    ) WITHOUT ROWID;
    -- dividends from before this upgrade were never tracked, so none of them is paid out afterwards
    INSERT INTO settings VALUES ('dividends_from', unixepoch());
    PRAGMA user_version = 7;
    """,
    """
    -- a good-for-the-day order ends at the close of its session (a moment); a good-till-cancelled one has none
    ALTER TABLE orders ADD COLUMN expires_at INTEGER;
    PRAGMA user_version = 8;
    """,
]


def _run(conn, script):
    try:
        conn.executescript("BEGIN;" + script + "COMMIT;")
    except sqlite3.Error:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as conn:
        conn.execute("PRAGMA journal_mode = WAL")  # readers never wait for a writer
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(UPGRADES) + 1:
            raise RuntimeError("This data was made by a newer Paper Trader. Update the app instead of opening it with this one.")
        if version == 0:
            _run(conn, (ROOT / "schema.sql").read_text(encoding="utf-8"))
        elif version <= len(UPGRADES):
            # a copy as it was, in case an upgrade step goes wrong on someone's real data
            with closing(sqlite3.connect(DB_PATH.with_name(f"{DB_PATH.stem}-v{version}-backup.db"))) as copy:
                conn.backup(copy)
        for script in UPGRADES[conn.execute("PRAGMA user_version").fetchone()[0] - 1:]:
            _run(conn, script)
