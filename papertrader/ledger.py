"""Paper ledger: portfolios, orders, fills and positions. Every change is one all-or-nothing transaction."""

import math
import sqlite3
import time
from dataclasses import dataclass

from . import db, market


class LedgerError(Exception):
    """A refused action. The message is written for the user and shown as is."""

    status = 400
    code = "refused"


class InsufficientFunds(LedgerError):
    code = "insufficient_funds"


class NotEnoughShares(LedgerError):
    code = "not_enough_shares"


class NotFound(LedgerError):
    status = 404
    code = "not_found"


class Conflict(LedgerError):
    status = 409
    code = "conflict"


@dataclass(frozen=True)
class Costs:
    commission_cents: int = 0  # per order
    commission_bps: int = 0  # of the order's value; 1 bps = 0.01%
    slippage_bps: int = 0


def money(cents):
    dollars, rest = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}${dollars:,}.{rest:02d}"


def avg_cost(basis_cents, shares):
    """Cost per share (for a short, what each share sold for), rounded half up to the cent."""
    basis_cents, shares = abs(basis_cents), abs(shares)
    return (2 * basis_cents + shares) // (2 * shares)


# A short's sale money stays as collateral with half as much again from free cash (150%, as US margin rules ask),
# and the short is bought back once that collateral is only 130% of what buying it back costs.
def _collateral(basis_cents):
    """Collateral a short position holds: 150% of what its sales brought in (its basis is minus that)."""
    return max(0, (1 - 3 * basis_cents) // 2)


COLLATERAL_SQL = ("SELECT COALESCE(SUM(MAX(0, (1 - 3 * cost_basis_cents) / 2)), 0) AS c FROM positions"
                  " WHERE account_id = ? AND shares < 0")


def buy_in_price(shares, basis_cents):
    """Price per share at which a short's collateral falls to 130% of what buying it back costs."""
    return _ceil_div(10 * _collateral(basis_cents), 13 * -shares)


def _short_margin(basis_cents, proceeds):
    """Free cash a short sale ties up: the extra collateral, less the sale's own money."""
    return _collateral(basis_cents - proceeds) - _collateral(basis_cents) - proceeds


def _removed(basis_cents, owned, shares):
    """The part of a position's basis that closing shares of it takes away, rounded toward zero."""
    if shares == abs(owned):
        return basis_cents
    part = abs(basis_cents) * shares // abs(owned)
    return part if basis_cents >= 0 else -part


EXPIRED = "Good for the day: the price wasn't reached before the close."


def _now():
    return int(time.time())


def _ceil_div(a, b):
    return -(-a // b)


def _rows(conn, sql, params=()):
    # fetchall steps the statement to the end, so a RETURNING write is finished before COMMIT
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def fill_terms(side, shares, price_cents, costs, slip=True):
    """(price, commission, cash moved) for a fill at price_cents. Every rounding goes against the trader,
    so the ledger can never create money."""
    if slip and side == "BUY":
        price_cents = _ceil_div(price_cents * (10_000 + costs.slippage_bps), 10_000)
    elif slip:
        price_cents = max(1, price_cents * (10_000 - costs.slippage_bps) // 10_000)
    value = shares * price_cents
    fee = costs.commission_cents + _ceil_div(value * costs.commission_bps, 10_000)
    return price_cents, fee, value + fee if side == "BUY" else value - fee


# portfolios


def account(account_id):
    rows = db.query("SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not rows:
        raise NotFound(f"There is no portfolio {account_id}.")
    return rows[0]


def accounts(include_archived=False):
    """Live portfolios; replays are listed by replays()."""
    where = "replay_at IS NULL" + ("" if include_archived else " AND archived_at IS NULL")
    return db.query(f"SELECT * FROM accounts WHERE {where} ORDER BY id")


def live_only(account_id):
    """Refuse a replay where only a live portfolio makes sense."""
    acct = account(account_id)
    if acct["replay_at"] is not None:
        raise LedgerError(f"{acct['name']} is a replay: trade it from the Replay view.")
    return acct


def replays():
    return db.query("SELECT * FROM accounts WHERE replay_at IS NOT NULL AND archived_at IS NULL ORDER BY id DESC")


def open_replay(symbol, start_ts, cash):
    with db.tx() as conn:
        if cash <= 0:
            raise LedgerError("Starting cash has to be more than $0.00.")
        day = time.strftime("%Y-%m-%d", time.gmtime(start_ts + 43_200))
        return _rows(
            conn,
            "INSERT INTO accounts (name, starting_cash_cents, cash_balance_cents, created_at, replay_symbol, replay_at)"
            " VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
            (f"{symbol} from {day}", cash, cash, start_ts, symbol, start_ts),
        )[0]


def move_replay_clock(account_id, ts):
    with db.tx() as conn:
        conn.execute("UPDATE accounts SET replay_at = ? WHERE id = ? AND replay_at IS NOT NULL", (ts, account_id))


def archive_replay(account_id, now=None):
    with db.tx() as conn:
        if not _rows(conn, "SELECT 1 FROM accounts WHERE id = ? AND replay_at IS NOT NULL", (account_id,)):
            raise NotFound(f"There is no replay {account_id}.")
        conn.execute("UPDATE orders SET status = 'CANCELLED', reason = 'The replay was closed.', closed_at = ?"
                     " WHERE account_id = ? AND status = 'OPEN'", (now or _now(), account_id))
        conn.execute("UPDATE accounts SET archived_at = ? WHERE id = ? AND archived_at IS NULL",
                     (now or _now(), account_id))


def _live_account(conn, account_id):
    rows = _rows(conn, "SELECT * FROM accounts WHERE id = ?", (account_id,))
    if not rows:
        raise NotFound(f"There is no portfolio {account_id}.")
    if rows[0]["archived_at"] is not None:
        raise Conflict(f"{rows[0]['name']} was reset, so this old copy is read-only.")
    return rows[0]


def _clean_name(name):
    if not name.strip():
        raise LedgerError("Give the portfolio a name.")
    return name.strip()


def _open_account(conn, name, cash):
    if cash <= 0:
        raise LedgerError("Starting cash has to be more than $0.00.")
    try:
        return _rows(
            conn,
            "INSERT INTO accounts (name, starting_cash_cents, cash_balance_cents) VALUES (?, ?, ?) RETURNING *",
            (name, cash, cash),
        )[0]
    except sqlite3.IntegrityError:
        raise Conflict(f"There is already a portfolio called {name}.") from None


def create_account(name, starting_cash_cents):
    name = _clean_name(name)
    with db.tx() as conn:
        return _open_account(conn, name, starting_cash_cents)


def rename_account(account_id, name):
    name = _clean_name(name)
    with db.tx() as conn:
        _live_account(conn, account_id)
        try:
            return _rows(conn, "UPDATE accounts SET name = ? WHERE id = ? RETURNING *", (name, account_id))[0]
        except sqlite3.IntegrityError:
            raise Conflict(f"There is already a portfolio called {name}.") from None


def reset_account(account_id, starting_cash_cents=None, now=None):
    """Archive the portfolio (its history stays readable) and open a fresh one under the same name."""
    now = now or _now()
    with db.tx() as conn:
        old = _live_account(conn, account_id)
        conn.execute(
            "UPDATE orders SET status = 'CANCELLED', reason = 'The portfolio was reset.', closed_at = ?"
            " WHERE account_id = ? AND status = 'OPEN'",
            (now, account_id),
        )
        conn.execute("UPDATE accounts SET archived_at = ? WHERE id = ?", (now, account_id))
        return _open_account(conn, old["name"], starting_cash_cents or old["starting_cash_cents"])


# what is held


def _owned(conn, account_id, symbol):
    rows = _rows(
        conn, "SELECT shares, cost_basis_cents FROM positions WHERE account_id = ? AND symbol = ?", (account_id, symbol)
    )
    return (rows[0]["shares"], rows[0]["cost_basis_cents"]) if rows else (0, 0)


def _held(conn, account_id, symbol, skip_order):
    """Cash held by open orders, shares of symbol held by open sells, and short shares held by open buys
    of symbol, leaving out skip_order."""
    row = _rows(
        conn,
        "SELECT COALESCE(SUM(reserved_cents), 0) AS cash,"
        " COALESCE(SUM(CASE WHEN side = 'SELL' AND NOT short AND symbol = ? THEN shares END), 0) AS selling,"
        " COALESCE(SUM(CASE WHEN side = 'BUY' AND symbol = ? THEN shares END), 0) AS buying"
        " FROM orders WHERE account_id = ? AND status = 'OPEN' AND id IS NOT ?",
        (symbol, symbol, account_id, skip_order),
    )[0]
    return row["cash"], row["selling"], row["buying"]


def _check_cash(conn, acct, symbol, needed, skip_order=None, released=0, short=False):
    """released: collateral that buying back part of a short frees for this order."""
    held, _, _ = _held(conn, acct["id"], symbol, skip_order)
    backing = _rows(conn, COLLATERAL_SQL, (acct["id"],))[0]["c"]
    free = acct["cash_balance_cents"] - held - backing + released
    if needed > free:
        note = (f" {money(held)} is held for open orders." if held else "") + (
            f" {money(backing - released)} backs your short sales." if backing - released else "")
        what = f"selling short needs {money(needed)} of margin" if short else f"this order needs {money(needed)}"
        raise InsufficientFunds(f"Not enough cash: {what} and you have {money(free)}.{note}")


def _check_shares(conn, account_id, symbol, wanted, skip_order=None):
    owned, _ = _owned(conn, account_id, symbol)
    _, held, _ = _held(conn, account_id, symbol, skip_order)
    if wanted > owned - held:
        if owned <= 0:
            raise NotEnoughShares(f"You don't own any {symbol}. Sell short to bet on it falling.")
        note = f" {held} are already in open orders." if held else ""
        raise NotEnoughShares(f"You own {owned} {symbol}, so you can sell up to {owned - held}.{note}")


def _check_cover(conn, account_id, symbol, owned, wanted, skip_order=None):
    _, _, held = _held(conn, account_id, symbol, skip_order)
    if wanted > -owned - held:
        note = f" {held} are already in open orders." if held else ""
        raise NotEnoughShares(f"You're short {-owned} {symbol}, so you can buy back up to {-owned - held}.{note}")


def _check_short(owned, symbol, proceeds):
    if owned > 0:
        raise NotEnoughShares(f"You own {owned} {symbol}: sell those before selling short.")
    if proceeds <= 0:  # a short's basis is minus what it brought in, so it has to bring something in
        raise LedgerError("This short sale wouldn't cover its commission.")


# orders


def _new_order(conn, account_id, symbol, side, kind, shares, limit_cents, stop_cents, reserved, now, short=False,
               reason=None, expires_at=None):
    if shares < 1:
        raise LedgerError("Enter at least 1 share.")
    return _rows(
        conn,
        "INSERT INTO orders (account_id, symbol, side, type, shares, limit_cents, stop_cents, reserved_cents, created_at,"
        " short, reason, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *",
        (account_id, symbol, side, kind, shares, limit_cents, stop_cents, reserved, now, int(short), reason, expires_at),
    )[0]


def _fill(conn, order, price_cents, now, costs, slip, forced=False):
    """Book one fill inside the caller's transaction. Claiming the order first means it can only fill once.
    forced: a buy-in, which has already checked what the cash can pay."""
    claimed = conn.execute(
        "UPDATE orders SET status = 'FILLED', closed_at = ? WHERE id = ? AND status = 'OPEN'", (now, order["id"])
    ).rowcount
    if not claimed:
        raise Conflict("This order is no longer open.")
    acct = _live_account(conn, order["account_id"])
    side, symbol, shares = order["side"], order["symbol"], order["shares"]
    price, fee, total = fill_terms(side, shares, price_cents, costs, slip)
    slipped = abs(price - price_cents) * shares
    owned, basis = _owned(conn, acct["id"], symbol)
    cash_change = total if side == "SELL" else -total
    if side == "SELL" and not order["short"] or side == "BUY" and owned < 0:  # closing some of a position
        if side == "SELL":
            _check_shares(conn, acct["id"], symbol, shares, order["id"])
        elif not forced:
            _check_cover(conn, acct["id"], symbol, owned, shares, order["id"])
        removed = _removed(basis, owned, shares)
        if side == "BUY" and not forced:
            _check_cash(conn, acct, symbol, total, order["id"], released=_collateral(basis) - _collateral(basis - removed))
        realized = cash_change - removed
    else:  # opening or adding to one; the basis takes the cash paid, or minus the cash a short sale brings in
        if side == "BUY":
            _check_cash(conn, acct, symbol, total, order["id"])
        else:
            _check_short(owned, symbol, total)
            _check_cash(conn, acct, symbol, _short_margin(basis, total), order["id"], short=True)
        removed, realized = cash_change, None
    if acct["cash_balance_cents"] + cash_change < 0:
        raise InsufficientFunds(f"Not enough cash to pay this sale's {money(fee)} commission.")
    left = owned + (shares if side == "BUY" else -shares)
    if left:
        conn.execute(
            "INSERT INTO positions (account_id, symbol, shares, cost_basis_cents) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (account_id, symbol) DO UPDATE SET shares = excluded.shares,"
            " cost_basis_cents = excluded.cost_basis_cents",
            (acct["id"], symbol, left, basis - removed),
        )
    else:
        conn.execute("DELETE FROM positions WHERE account_id = ? AND symbol = ?", (acct["id"], symbol))
    cash_after = _rows(
        conn,
        "UPDATE accounts SET cash_balance_cents = cash_balance_cents + ? WHERE id = ? RETURNING cash_balance_cents",
        (cash_change, acct["id"]),
    )[0]["cash_balance_cents"]
    trade = _rows(
        conn,
        "INSERT INTO trades (order_id, account_id, symbol, side, shares, price_cents, commission_cents, total_cents,"
        " realized_pnl_cents, cash_after_cents, executed_at, slippage_cents) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " RETURNING *",
        (order["id"], acct["id"], symbol, side, shares, price, fee, total, realized, cash_after, now, slipped),
    )[0]
    return {**trade, "type": order["type"]}


def execute_market(account_id, symbol, side, shares, price_cents, costs=Costs(), now=None, short=False):
    """Fill a market order now at price_cents. A refused order leaves no trace. short: a sell may open or add to
    a short; without it a sell only sells shares held."""
    now = now or _now()
    with db.tx() as conn:
        _live_account(conn, account_id)
        order = _new_order(conn, account_id, symbol, side, "MARKET", shares, None, None, 0, now, short and side == "SELL")
        return _fill(conn, order, price_cents, now, costs, slip=True)


def place_order(
    account_id, symbol, side, kind, shares, limit_cents=None, stop_cents=None, ref_price_cents=None,
    costs=Costs(), now=None, short=False, expires_at=None,
):
    """Open an order that waits for its price: a limit, a stop, or a market order queued while the market is closed.
    A buy holds the cash it may need and a short sale its margin. expires_at: the moment a good-for-the-day order
    ends (see expire); without it the order stays until it fills or is cancelled."""
    now = now or _now()
    if expires_at is not None and expires_at <= now:
        raise LedgerError("This order would already be over: its day has ended.")
    if kind == "LIMIT" and not (limit_cents and stop_cents is None):
        raise LedgerError("A limit order needs a limit price.")
    if kind == "STOP" and not (stop_cents and limit_cents is None):
        raise LedgerError("A stop order needs a stop price.")
    if kind == "MARKET" and (limit_cents or stop_cents or not ref_price_cents):
        raise LedgerError("A queued market order needs the current price and no limit or stop.")
    if kind == "STOP" and ref_price_cents:
        if side == "BUY" and stop_cents <= ref_price_cents:
            raise LedgerError(f"A buy stop has to be above the current price ({money(ref_price_cents)}).")
        if side == "SELL" and stop_cents >= ref_price_cents:
            raise LedgerError(f"A sell stop has to be below the current price ({money(ref_price_cents)}).")
    short = short and side == "SELL"
    with db.tx() as conn:
        acct = _live_account(conn, account_id)
        owned, basis = _owned(conn, account_id, symbol)
        reserved, estimate = 0, {"LIMIT": limit_cents, "STOP": stop_cents, "MARKET": ref_price_cents}[kind]
        if side == "BUY":
            reserved = fill_terms("BUY", shares, estimate, costs, slip=kind != "LIMIT")[2]
            if owned < 0:  # buying back: the collateral it frees pays for some of it
                _check_cover(conn, account_id, symbol, owned, shares)
                reserved -= _collateral(basis) - _collateral(basis - _removed(basis, owned, shares))
            reserved = max(0, reserved)
            _check_cash(conn, acct, symbol, reserved)
        elif short:
            proceeds = fill_terms("SELL", shares, estimate, costs, slip=kind != "LIMIT")[2]
            _check_short(owned, symbol, proceeds)
            reserved = max(0, _short_margin(basis, proceeds))
            _check_cash(conn, acct, symbol, reserved, short=True)
        else:
            _check_shares(conn, account_id, symbol, shares)
        return _new_order(conn, account_id, symbol, side, kind, shares, limit_cents, stop_cents, reserved, now, short,
                          expires_at=expires_at)


def cancel_order(order_id, now=None):
    with db.tx() as conn:
        rows = _rows(
            conn,
            "UPDATE orders SET status = 'CANCELLED', closed_at = ? WHERE id = ? AND status = 'OPEN' RETURNING *",
            (now or _now(), order_id),
        )
        if rows:
            return rows[0]
        found = _rows(conn, "SELECT status FROM orders WHERE id = ?", (order_id,))
    if not found:
        raise NotFound(f"There is no order {order_id}.")
    raise Conflict(f"This order is already {found[0]['status'].lower()}.")


def trigger_price(order, bar):
    """Price an open order fills at on this bar, or None. A live tick is a bar with one price."""
    side, kind = order["side"], order["type"]
    if kind == "MARKET":
        return bar["open"]
    if kind == "LIMIT":
        limit = order["limit_cents"]
        if side == "BUY" and bar["low"] <= limit:
            return min(limit, bar["open"])
        if side == "SELL" and bar["high"] >= limit:
            return max(limit, bar["open"])
        return None
    stop = order["stop_cents"]
    if side == "BUY" and bar["high"] >= stop:
        return max(stop, bar["open"])
    if side == "SELL" and bar["low"] <= stop:
        return min(stop, bar["open"])
    return None


def expire(now, symbols=None, account_id=None):
    """End the good-for-the-day orders whose day is over at now, releasing what they held. Their orders were matched
    first (a bar that began at or after the end doesn't count), so only orders that never reached their price end
    here. symbols: only these symbols' orders. Live portfolios, or one replay's account_id. Returns the orders ended."""
    where, params = ("o.account_id = ?", [account_id]) if account_id else ("a.replay_at IS NULL", [])
    if symbols is not None:
        where, params = where + f" AND o.symbol IN ({','.join('?' * len(symbols))})", [*params, *symbols]
    with db.tx() as conn:
        due = _rows(conn, "SELECT o.id FROM orders o JOIN accounts a ON a.id = o.account_id"
                          f" WHERE o.status = 'OPEN' AND o.expires_at <= ? AND {where}", [now, *params])
        return [_rows(conn, "UPDATE orders SET status = 'CANCELLED', reason = ?, closed_at = expires_at WHERE id = ?"
                            " RETURNING *", (EXPIRED, row["id"]))[0] for row in due]


def _reject(order, reason, now):
    with db.tx() as conn:
        rejected = conn.execute(
            "UPDATE orders SET status = 'REJECTED', reason = ?, closed_at = ? WHERE id = ? AND status = 'OPEN'",
            (reason, now, order["id"]),
        ).rowcount
    if rejected:
        return {"order_id": order["id"], "account_id": order["account_id"], "symbol": order["symbol"],
                "status": "REJECTED", "reason": reason}
    return None


def match(symbol, bars, costs=Costs(), account_id=None):
    """Fill the symbol's open orders and buy-ins against bars (oldest first), booking fills in the order they
    happened. Live prices only reach live portfolios; a replay passes its own account_id with the day it moves to."""
    whose = ("a.id = ?", (symbol, account_id)) if account_id else ("a.replay_at IS NULL", (symbol,))
    events, tried, wait = [], set(), {}  # orders booked or refused; account -> first bar its buy-in may use
    while hit := _next_hit(bars, whose, tried, wait):
        ts, order_id, order, price = hit
        if not order_id:
            event = _buy_in(order, price, ts, costs)
            # a partial buy-in left nothing to pay for more, so later bars can't buy back more either
            wait[order["account_id"]] = ts + 1 if event else math.inf
            events += [event] if event else []
            continue
        tried.add(order_id)
        try:
            with db.tx() as conn:
                events.append(_fill(conn, order, price, ts, costs, slip=order["type"] != "LIMIT"))
        except Conflict:
            continue  # cancelled, or filled by another run meanwhile
        except LedgerError as refused:
            if event := _reject(order, str(refused), ts):
                events.append(event)
    return events


def _next_hit(bars, whose, tried, wait):
    """The earliest fill still to book: an open order reaching its price, or a short its buy-in price, which is
    a buy stop. Read again after every fill, since a fill can open, grow or close a short."""
    hits = []
    for order in db.query("SELECT o.* FROM orders o JOIN accounts a ON a.id = o.account_id"
                          f" WHERE o.symbol = ? AND o.status = 'OPEN' AND {whose[0]}", whose[1]):
        if order["id"] in tried:
            continue
        for bar in bars:
            # a bar that began before the order existed may have traded before it, so it doesn't count
            if order["created_at"] <= bar["ts"] < (order["expires_at"] or math.inf) and (price := trigger_price(order, bar)) is not None:
                hits.append((bar["ts"], order["id"], order, price))
                break
    for pos in db.query("SELECT p.*, (SELECT MAX(executed_at) FROM trades t WHERE t.account_id = p.account_id"
                        " AND t.symbol = p.symbol) AS since FROM positions p JOIN accounts a ON a.id = p.account_id"
                        f" WHERE p.symbol = ? AND p.shares < 0 AND a.archived_at IS NULL AND {whose[0]}", whose[1]):
        stop = {"side": "BUY", "type": "STOP", "stop_cents": buy_in_price(pos["shares"], pos["cost_basis_cents"])}
        start = max(pos["since"] or 0, wait.get(pos["account_id"], 0))
        for bar in bars:
            if bar["ts"] >= start and (price := trigger_price(stop, bar)) is not None:
                hits.append((bar["ts"], 0, pos, price))
                break
    return min(hits, key=lambda hit: hit[:2], default=None)


def _buy_in(pos, price, now, costs):
    """Buy back a short whose collateral fell to 130% of what buying it back costs, cancelling the open orders
    that would buy it back or add to it. If a jump took the price past what the cash can pay, it buys back
    as many shares as the cash allows."""
    if account(pos["account_id"])["cash_balance_cents"] < fill_terms("BUY", 1, price, costs)[2]:
        return None  # not even one share, so don't take the write lock on every tick to find that out
    with db.tx() as conn:
        owned, _ = _owned(conn, pos["account_id"], pos["symbol"])
        if owned >= 0:
            return None
        cash = _live_account(conn, pos["account_id"])["cash_balance_cents"]
        shares = min(-owned, cash // fill_terms("BUY", 1, price, costs)[0])
        while shares and fill_terms("BUY", shares, price, costs)[2] > cash:
            shares -= 1
        if not shares:
            return None
        conn.execute("UPDATE orders SET status = 'CANCELLED', reason = 'The forced buy-in bought the short back.',"
                     " closed_at = ? WHERE account_id = ? AND symbol = ? AND (side = 'BUY' OR short) AND status = 'OPEN'",
                     (now, pos["account_id"], pos["symbol"]))
        reason = f"Forced buy-in: at {money(price)} the collateral was down to 130% of the cost of buying back."
        order = _new_order(conn, pos["account_id"], pos["symbol"], "BUY", "MARKET", shares, None, None, 0, now,
                           reason=reason)
        return {**_fill(conn, order, price, now, costs, slip=True, forced=True), "buy_in": True}


# splits


def _split_name(ratio):
    return f"{ratio:g}-for-1" if ratio >= 1 else f"1-for-{1 / ratio:g}"


def _whole(x):
    return math.floor(x + 1e-9)  # 30 * 0.1 is 3.0000000000000004 in floating point


def apply_splits(symbol, now=None):
    """Put every portfolio and open order on the new share count of each split not applied yet. Shares held
    through the split multiply, a leftover fraction is paid in cash at the last close (per new share), and open orders keep
    their value. Shares traded since the split began are already on the new count."""
    now, changes = now or _now(), []
    if not db.query("SELECT 1 FROM splits WHERE symbol = ? AND applied_at IS NULL", (symbol,)):
        return changes  # the usual case, without taking the write lock
    with db.tx() as conn:
        for split in _rows(conn, "SELECT ts, ratio FROM splits WHERE symbol = ? AND applied_at IS NULL ORDER BY ts",
                           (symbol,)):
            ts, ratio, name = split["ts"], split["ratio"], _split_name(split["ratio"])
            last = _rows(conn, "SELECT close_cents FROM bars WHERE symbol = ? AND interval = '1d' AND ts < ?"
                               " ORDER BY ts DESC LIMIT 1", (symbol, ts))
            fetched = _rows(conn, "SELECT fetched_at FROM fetches WHERE symbol = ? AND interval = '1d'", (symbol,))
            # Yahoo re-adjusts old bars once the split is live. Bars fetched before the open are still on the old
            # share count, so the last close is divided by the ratio to be a price per new share.
            close = last[0]["close_cents"] if last else 0
            if fetched and fetched[0]["fetched_at"] < market.session_open(ts):
                close = close / ratio
            # replays trade on bars that are already split-adjusted, so only live portfolios move
            for pos in _rows(conn, "SELECT p.* FROM positions p JOIN accounts a ON a.id = p.account_id"
                                   " WHERE p.symbol = ? AND a.replay_at IS NULL", (symbol,)):
                since = _rows(conn, "SELECT COALESCE(SUM(CASE side WHEN 'BUY' THEN shares ELSE -shares END), 0) AS n"
                                    " FROM trades WHERE account_id = ? AND symbol = ? AND executed_at >= ?",
                              (pos["account_id"], symbol, ts))[0]["n"]
                before = pos["shares"] - since
                if not before:
                    continue
                # a short rounds down too: it owes the fraction more and gets its value, as if sold short at the last close
                exact = before * ratio
                after = _whole(exact)
                cash = int((exact - after) * close)
                if after + since:
                    basis = pos["cost_basis_cents"] - int(pos["cost_basis_cents"] * (exact - after) / (exact + since))
                    conn.execute("UPDATE positions SET shares = ?, cost_basis_cents = ? WHERE account_id = ? AND symbol = ?",
                                 (after + since, basis, pos["account_id"], symbol))
                else:
                    conn.execute("DELETE FROM positions WHERE account_id = ? AND symbol = ?", (pos["account_id"], symbol))
                conn.execute("UPDATE accounts SET cash_balance_cents = cash_balance_cents + ? WHERE id = ?",
                             (cash, pos["account_id"]))
                conn.execute("INSERT INTO split_changes VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (pos["account_id"], symbol, ts, ratio, before, after, cash))
                changes.append({"symbol": symbol, "account_id": pos["account_id"], "split": name,
                                "shares_before": before, "shares_after": after, "cash_cents": cash})
            for order in _rows(conn, "SELECT o.* FROM orders o JOIN accounts a ON a.id = o.account_id"
                                     " WHERE o.symbol = ? AND o.status = 'OPEN' AND o.created_at < ? AND a.replay_at IS NULL",
                               (symbol, ts)):
                shares = _whole(order["shares"] * ratio)
                if not shares:
                    conn.execute("UPDATE orders SET status = 'CANCELLED', reason = ?, closed_at = ? WHERE id = ?",
                                 (f"The {name} split left this order with less than 1 share.", now, order["id"]))
                    continue
                price = {k: max(1, int(order[k] / ratio + 0.5)) if order[k] else None for k in ("limit_cents", "stop_cents")}
                conn.execute("UPDATE orders SET shares = ?, limit_cents = ?, stop_cents = ? WHERE id = ?",
                             (shares, price["limit_cents"], price["stop_cents"], order["id"]))
            conn.execute("UPDATE splits SET applied_at = ? WHERE symbol = ? AND ts = ?", (now, symbol, ts))
    return changes


# dividends


def apply_dividends(symbol, now=None):
    """Pay each dividend not applied yet to the live portfolios that held the shares before the ex-date's open:
    a long is credited its shares times the amount, rounded down to the cent, and a short owes it, rounded up,
    taken from cash as far as cash reaches. Trades from the ex-date's open on don't count. A dividend is left
    unpaid when a split since its ex-date makes the share count unclear, when it is before the app began
    tracking dividends, or when it is bigger than the share's previous close."""
    now, changes = now or _now(), []
    if not db.query("SELECT 1 FROM dividends WHERE symbol = ? AND applied_at IS NULL", (symbol,)):
        return changes  # the usual case, without taking the write lock
    with db.tx() as conn:
        since = _rows(conn, "SELECT value FROM settings WHERE key = 'dividends_from'")
        since = int(since[0]["value"]) if since else 0
        for div in _rows(conn, "SELECT ts, amount_micro FROM dividends WHERE symbol = ? AND applied_at IS NULL"
                               " ORDER BY ts", (symbol,)):
            ts, micro, opened = div["ts"], div["amount_micro"], market.session_open(div["ts"])
            if now < opened:
                continue  # not ex yet
            prev = _rows(conn, "SELECT close_cents FROM bars WHERE symbol = ? AND interval = '1d' AND ts < ?"
                               " ORDER BY ts DESC LIMIT 1", (symbol, ts))
            split = _rows(conn, "SELECT 1 FROM splits WHERE symbol = ? AND ts >= ?", (symbol, ts))
            odd = split or ts < since or (prev and micro > prev[0]["close_cents"] * 10_000)
            for acct in [] if odd else _rows(
                    conn, "SELECT a.id, a.cash_balance_cents AS cash,"
                          " COALESCE((SELECT shares FROM positions p WHERE p.account_id = a.id AND p.symbol = :s), 0) AS held,"
                          " (SELECT COALESCE(SUM(CASE side WHEN 'BUY' THEN shares ELSE -shares END), 0) FROM trades t"
                          "  WHERE t.account_id = a.id AND t.symbol = :s AND t.executed_at >= :open) AS since"
                          " FROM accounts a WHERE a.replay_at IS NULL AND a.archived_at IS NULL", {"s": symbol, "open": opened}):
                before = acct["held"] - acct["since"]
                if not before:
                    continue
                owed = abs(before) * micro
                if before > 0:
                    cash, unpaid = owed // 10_000, 0
                else:
                    due = _ceil_div(owed, 10_000)
                    cash, unpaid = -min(due, acct["cash"]), due - min(due, acct["cash"])
                conn.execute("UPDATE accounts SET cash_balance_cents = cash_balance_cents + ? WHERE id = ?",
                             (cash, acct["id"]))
                conn.execute("INSERT INTO dividend_changes VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (acct["id"], symbol, ts, before, micro, cash, unpaid))
                changes.append({"symbol": symbol, "account_id": acct["id"], "shares": before,
                                "cash_cents": cash, "unpaid_cents": unpaid})
            conn.execute("UPDATE dividends SET applied_at = ? WHERE symbol = ? AND ts = ?", (now, symbol, ts))
    return changes


def dividends(account_id):
    """What dividends did to the portfolio, newest first: cash is negative for a short that paid."""
    return db.query("SELECT * FROM dividend_changes WHERE account_id = ? ORDER BY ts DESC, symbol", (account_id,))


# reading


def positions(account_id):
    return db.query(
        "SELECT symbol, shares, cost_basis_cents FROM positions WHERE account_id = ? ORDER BY symbol", (account_id,)
    )


def orders(account_id, status="OPEN"):
    return db.query(
        "SELECT * FROM orders WHERE account_id = ? AND status = ? ORDER BY created_at DESC, id DESC",
        (account_id, status),
    )


def history(account_id, page=1, page_size=50, symbol=None, side=None):
    where, params = "t.account_id = ?", [account_id]
    if symbol:
        where, params = where + " AND t.symbol = ?", [*params, symbol]
    if side:
        where, params = where + " AND t.side = ?", [*params, side]
    total = db.query(f"SELECT COUNT(*) AS n FROM trades t WHERE {where}", params)[0]["n"]
    items = db.query(
        f"SELECT t.*, o.type FROM trades t JOIN orders o ON o.id = t.order_id WHERE {where}"
        " ORDER BY t.executed_at DESC, t.id DESC LIMIT ? OFFSET ?",
        [*params, page_size, (page - 1) * page_size],
    )
    return {"items": items, "page": page, "page_size": page_size, "total": total}


def portfolio(account_id, price, prev_close, day_start):
    """Value the portfolio. price(symbol) and prev_close(symbol) give cents or None. Today's change runs from
    the previous close for shares held overnight and from the fill price for shares traded since day_start."""
    acct = account(account_id)
    held = {p["symbol"]: p for p in positions(account_id)}
    today = db.query(
        "SELECT symbol, side, shares, total_cents FROM trades WHERE account_id = ? AND executed_at >= ?",
        (account_id, day_start),
    )
    totals = db.query(
        "SELECT (SELECT COALESCE(SUM(realized_pnl_cents), 0) FROM trades WHERE account_id = :a) AS realized,"
        " (SELECT COALESCE(SUM(reserved_cents), 0) FROM orders WHERE account_id = :a AND status = 'OPEN') AS reserved",
        {"a": account_id},
    )[0]
    backing = db.query(COLLATERAL_SQL, (account_id,))[0]["c"]
    rows, day_change, sign = [], 0, {"BUY": 1, "SELL": -1}
    for symbol in sorted(held.keys() | {t["symbol"] for t in today}):
        pos = held.get(symbol, {"shares": 0, "cost_basis_cents": 0})
        shares, basis = pos["shares"], pos["cost_basis_cents"]
        last = price(symbol) or prev_close(symbol) or (basis // shares if shares else 0)
        prev = prev_close(symbol) or last
        bought = sum(sign[t["side"]] * t["shares"] for t in today if t["symbol"] == symbol)
        spent = sum(sign[t["side"]] * t["total_cents"] for t in today if t["symbol"] == symbol)
        change = shares * last - (shares - bought) * prev - spent
        day_change += change
        if shares:
            rows.append({
                "symbol": symbol, "shares": shares, "cost_basis_cents": basis,
                "avg_cost_cents": avg_cost(basis, shares), "last_cents": last,
                "prev_close_cents": prev, "market_value_cents": shares * last,
                "unrealized_pnl_cents": shares * last - basis, "day_change_cents": change,
            })
    invested = sum(r["market_value_cents"] for r in rows)
    cash = acct["cash_balance_cents"]
    return {
        "account": acct,
        "cash_cents": cash,
        "buying_power_cents": cash - totals["reserved"] - backing,
        "invested_cents": invested,
        "total_value_cents": cash + invested,
        "total_return_cents": cash + invested - acct["starting_cash_cents"],
        "realized_pnl_cents": totals["realized"],
        "unrealized_pnl_cents": sum(r["unrealized_pnl_cents"] for r in rows),
        "day_change_cents": day_change,
        "positions": rows,
    }


def equity_curve(account_id, days, close_on):
    """Portfolio value at each day's close: cash then, plus the shares held then at that day's closing price.
    days are (daily bar start, moment of that day's close); close_on(symbol, day) gives cents."""
    return [value for value, _ in _walk(account_id, days, close_on)]


def max_drawdown(values, start=None):
    """The biggest fall from a peak, as a share of that peak: -0.1 is 10% down from the best close before it.
    start is what the portfolio opened with, so a fall before the first close counts too."""
    peak, worst = start, 0.0
    for value in values:
        peak = value if peak is None else max(peak, value)
        worst = min(worst, value / peak - 1) if peak else worst
    return worst


def report_card(account_id, days, close_on):
    """The trader's own record: how often closing a trade (a sale, or buying back a short) made money, how big
    wins and losses were, what costs took, and the share of days with money in the market."""
    sold = [r["realized_pnl_cents"] for r in db.query(
        "SELECT realized_pnl_cents FROM trades WHERE account_id = ? AND realized_pnl_cents IS NOT NULL", (account_id,))]
    wins, losses = [p for p in sold if p > 0], [p for p in sold if p < 0]
    costs = db.query("SELECT COALESCE(SUM(commission_cents), 0) AS fees, COALESCE(SUM(slippage_cents), 0) AS slip"
                     " FROM trades WHERE account_id = ?", (account_id,))[0]
    invested = [held for _, held in _walk(account_id, days, close_on)]
    paid = db.query("SELECT COALESCE(SUM(cash_cents), 0) AS n FROM dividend_changes WHERE account_id = ?", (account_id,))[0]["n"]
    return {
        "sells": len(sold), "wins": len(wins), "dividends_cents": paid,
        "avg_win_cents": round(sum(wins) / len(wins)) if wins else None,
        "avg_loss_cents": round(sum(losses) / len(losses)) if losses else None,
        "commission_cents": costs["fees"], "slippage_cents": costs["slip"],
        "time_in_market": sum(invested) / len(invested) if invested else None,  # None before the first close
    }


def _walk(account_id, days, close_on):
    """(value, holding anything) at each day's close."""
    acct = account(account_id)
    # cash_after_cents follows booking order, and a catch-up fill can be booked after a later one, so add up totals.
    # Closes are split-adjusted, so shares count on today's share count: (moment, symbol, shares, cash) per change
    trades = db.query("SELECT symbol, side, shares, total_cents, executed_at FROM trades WHERE account_id = ?",
                      (account_id,))
    paid = db.query("SELECT * FROM split_changes WHERE account_id = ?", (account_id,))
    dividend = db.query("SELECT ts, symbol, cash_cents FROM dividend_changes WHERE account_id = ?", (account_id,))
    replay = acct["replay_at"] is not None  # a replay trades split-adjusted prices, already on today's count
    factor = {s: (lambda ts: 1) if replay else market.split_factor(s) for s in {t["symbol"] for t in trades}}
    moves = sorted(
        [(t["executed_at"], t["symbol"], t["shares"] * factor[t["symbol"]](t["executed_at"]), -t["total_cents"])
         if t["side"] == "BUY" else
         (t["executed_at"], t["symbol"], -t["shares"] * factor[t["symbol"]](t["executed_at"]), t["total_cents"])
         for t in trades]
        + [(c["ts"], c["symbol"], (c["shares_after"] - c["shares_before"] * c["ratio"]) * factor[c["symbol"]](c["ts"]),
            c["cash_cents"]) for c in paid]  # the fraction paid out
        + [(d["ts"], d["symbol"], 0, d["cash_cents"]) for d in dividend],  # from the ex-date's day on
        key=lambda move: move[0],
    )
    values, held, cash, done, last = [], {}, acct["starting_cash_cents"], 0, {}
    for day, closed_at in days:
        while done < len(moves) and moves[done][0] <= closed_at:
            _, symbol, shares, money_in = moves[done]
            held[symbol], cash, done = held.get(symbol, 0) + shares, cash + money_in, done + 1
        holding = {symbol: n for symbol, n in held.items() if abs(n) > 1e-9}
        for symbol in holding:  # a day with no bar for a holding keeps its last known close instead of valuing it at 0
            last[symbol] = close_on(symbol, day) or last.get(symbol, 0)
        values.append((cash + round(sum(n * last[symbol] for symbol, n in holding.items())), bool(holding)))
    return values
