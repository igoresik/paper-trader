import sqlite3
import threading
from contextlib import closing

import pytest

from papertrader import db, ledger, market
from papertrader.ledger import Conflict, Costs, InsufficientFunds, NotEnoughShares

T0 = 1_760_000_000  # fixed clock for orders and bars


def account(cash=100_000):
    return ledger.create_account("Main", cash)["id"]


def buy(acc, shares, price, **kw):
    return ledger.execute_market(acc, "AAPL", "BUY", shares, price, **kw)


def sell(acc, shares, price, **kw):
    return ledger.execute_market(acc, "AAPL", "SELL", shares, price, **kw)


def short(acc, shares, price, **kw):
    return ledger.execute_market(acc, "AAPL", "SELL", shares, price, short=True, **kw)


def bar(ts, o, h=None, low=None):
    return {"ts": ts, "open": o, "high": h or o, "low": low or o, "close": o}


def snapshot():
    """Everything an order can touch, to prove a refused one changed nothing."""
    return [db.query(f"SELECT * FROM {table}") for table in ("accounts", "positions", "orders", "trades")]


def count(table):
    return db.query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


def run_together(fn, n):
    """Start n calls at the same moment and return how many were accepted."""
    start = threading.Barrier(n)
    results = []

    def worker():
        start.wait()
        try:
            fn()
            results.append(True)
        except ledger.LedgerError:
            results.append(False)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == n  # nothing failed in an unexpected way
    return results.count(True)


# market orders


def test_buy_takes_cash_and_opens_a_position():
    acc = account(100_000)
    receipt = buy(acc, 10, 1_050)
    assert (receipt["total_cents"], receipt["cash_after_cents"]) == (10_500, 89_500)
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": 10, "cost_basis_cents": 10_500}]
    assert count("trades") == 1


def test_buy_without_enough_cash_changes_nothing():
    acc = account(10_000)
    before = snapshot()
    with pytest.raises(InsufficientFunds, match=r"needs \$100\.01 and you have \$100\.00"):
        buy(acc, 1, 10_001)
    assert snapshot() == before


def test_cannot_sell_shares_you_do_not_own():
    acc = account()
    before = snapshot()
    with pytest.raises(NotEnoughShares, match="You don't own any AAPL"):
        sell(acc, 1, 1_000)
    assert snapshot() == before


def test_cannot_sell_more_than_you_own():
    acc = account()
    buy(acc, 5, 1_000)
    before = snapshot()
    with pytest.raises(NotEnoughShares, match="You own 5 AAPL, so you can sell up to 5"):
        sell(acc, 6, 1_000)
    assert snapshot() == before


def test_selling_everything_removes_the_position_and_books_the_profit():
    acc = account(100_000)
    buy(acc, 10, 1_000)
    receipt = sell(acc, 10, 1_200)
    assert (receipt["realized_pnl_cents"], receipt["cash_after_cents"]) == (2_000, 102_000)
    assert ledger.positions(acc) == []


def test_partial_sells_split_the_cost_basis_without_leftovers():
    acc = account(100_000)
    buy(acc, 3, 1_000, costs=Costs(commission_cents=1))  # basis 3,001 for 3 shares
    first = sell(acc, 1, 1_000)
    assert ledger.positions(acc)[0]["cost_basis_cents"] == 2_001
    last = sell(acc, 2, 1_000)
    assert first["realized_pnl_cents"] + last["realized_pnl_cents"] == -1  # only the commission was lost
    assert ledger.positions(acc) == []


def test_costs_always_round_against_the_trader():
    acc = account(1_000_000)
    costs = Costs(commission_bps=1, slippage_bps=3)
    bought = buy(acc, 7, 3_333, costs=costs)
    # 3,333 x 1.0003 = 3,333.9999 -> 3,334; commission 0.01% of 23,338 = 2.33 -> 3
    assert (bought["price_cents"], bought["commission_cents"], bought["total_cents"]) == (3_334, 3, 23_341)
    sold = sell(acc, 7, 3_333, costs=costs)
    # 3,333 x 0.9997 = 3,332.0001 -> 3,332; commission 0.01% of 23,324 = 2.33 -> 3
    assert (sold["price_cents"], sold["commission_cents"], sold["total_cents"]) == (3_332, 3, 23_321)


def test_the_trade_ledger_is_append_only():
    acc = account()
    buy(acc, 1, 1_000)
    for sql in ("UPDATE trades SET price_cents = 1", "DELETE FROM trades"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            with db.tx() as conn:
                conn.execute(sql)
    assert count("trades") == 1


def test_the_database_itself_refuses_negative_cash():
    acc = account(1_000)
    with pytest.raises(sqlite3.IntegrityError):
        with db.tx() as conn:
            conn.execute("UPDATE accounts SET cash_balance_cents = cash_balance_cents - 1001 WHERE id = ?", (acc,))
    assert ledger.account(acc)["cash_balance_cents"] == 1_000


def test_parallel_buys_never_spend_more_than_the_cash():
    acc = account(100_000)  # $1,000: room for exactly 10 shares at $100
    assert run_together(lambda: buy(acc, 1, 10_000), 20) == 10
    assert ledger.account(acc)["cash_balance_cents"] == 0
    assert ledger.positions(acc)[0]["shares"] == 10
    assert count("trades") == 10


def test_parallel_sells_never_sell_more_than_owned():
    acc = account(100_000)
    buy(acc, 5, 1_000)
    assert run_together(lambda: sell(acc, 1, 1_000), 10) == 5
    assert ledger.positions(acc) == []


# orders that wait for their price


@pytest.mark.parametrize(
    "side, kind, limit, stop, b, expected",
    [
        ("BUY", "LIMIT", 1_000, None, bar(T0, 1_010, 1_020, 1_005), None),  # never came down to the limit
        ("BUY", "LIMIT", 1_000, None, bar(T0, 1_010, 1_020, 995), 1_000),  # touched it
        ("BUY", "LIMIT", 1_000, None, bar(T0, 990, 995, 980), 990),  # opened below: the better price
        ("SELL", "LIMIT", 1_000, None, bar(T0, 990, 1_005, 980), 1_000),
        ("SELL", "LIMIT", 1_000, None, bar(T0, 1_010, 1_020, 1_005), 1_010),
        ("BUY", "STOP", None, 1_000, bar(T0, 990, 1_002, 985), 1_000),
        ("BUY", "STOP", None, 1_000, bar(T0, 1_010, 1_020, 1_005), 1_010),  # gapped over the stop: worse
        ("SELL", "STOP", None, 1_000, bar(T0, 1_010, 1_015, 998), 1_000),
        ("SELL", "STOP", None, 1_000, bar(T0, 990, 995, 980), 990),  # gapped under the stop
        ("SELL", "STOP", None, 1_000, bar(T0, 1_010, 1_020, 1_001), None),
        ("BUY", "MARKET", None, None, bar(T0, 1_234, 1_300, 1_200), 1_234),  # queued: the next open
    ],
)
def test_trigger_prices(side, kind, limit, stop, b, expected):
    order = {"side": side, "type": kind, "limit_cents": limit, "stop_cents": stop}
    assert ledger.trigger_price(order, b) == expected


def test_orders_ignore_prices_from_before_they_were_placed():
    acc = account(100_000)
    ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 10, limit_cents=1_000, now=T0)
    bars = [bar(T0 - 60, 990), bar(T0, 1_010, 1_020, 1_005), bar(T0 + 60, 1_004, 1_006, 999)]
    [fill] = ledger.match("AAPL", bars)
    assert (fill["price_cents"], fill["executed_at"]) == (1_000, T0 + 60)


def test_an_order_fills_only_once():
    acc = account(100_000)
    ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 10, limit_cents=1_000, now=T0)
    bars = [bar(T0 + 60, 999)]
    fills = []
    run_together(lambda: fills.extend(ledger.match("AAPL", bars)), 5)
    fills.extend(ledger.match("AAPL", bars))  # a catch-up run over the same bars
    assert len(fills) == 1
    assert count("trades") == 1


def test_queued_market_order_fills_at_the_next_open_with_slippage():
    acc = account(100_000)
    costs = Costs(slippage_bps=10)
    ledger.place_order(acc, "AAPL", "BUY", "MARKET", 2, ref_price_cents=1_000, costs=costs, now=T0)
    [fill] = ledger.match("AAPL", [bar(T0 + 3_600, 1_100, 1_150, 1_090)], costs)
    assert fill["price_cents"] == 1_102  # 1,100 + 0.1%, rounded up


def test_order_that_cannot_be_paid_at_fill_time_is_rejected():
    acc = account(10_000)
    ledger.place_order(acc, "AAPL", "BUY", "STOP", 9, stop_cents=1_100, ref_price_cents=1_000, now=T0)  # holds $99
    [event] = ledger.match("AAPL", [bar(T0 + 60, 1_200)])  # gapped to $12: needs $108
    assert event["status"] == "REJECTED"
    assert "Not enough cash" in event["reason"]
    assert ledger.positions(acc) == []
    assert ledger.account(acc)["cash_balance_cents"] == 10_000


def test_open_buy_orders_hold_cash_until_cancelled():
    acc = account(100_000)
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 90, limit_cents=1_000, now=T0)  # holds $900
    with pytest.raises(InsufficientFunds, match=r"\$900\.00 is held for open orders"):
        buy(acc, 2, 6_000)
    ledger.cancel_order(order["id"])
    buy(acc, 2, 6_000)


def test_open_sell_orders_hold_shares():
    acc = account(100_000)
    buy(acc, 5, 1_000)
    ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 4, limit_cents=1_500, now=T0)
    with pytest.raises(NotEnoughShares, match="sell up to 1"):
        sell(acc, 2, 1_000)


def test_buy_stop_must_be_above_the_current_price():
    acc = account()
    with pytest.raises(ledger.LedgerError, match="above the current price"):
        ledger.place_order(acc, "AAPL", "BUY", "STOP", 1, stop_cents=900, ref_price_cents=1_000)


def test_only_open_orders_can_be_cancelled():
    acc = account()
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 1, limit_cents=1_000, now=T0)
    ledger.cancel_order(order["id"])
    with pytest.raises(Conflict, match="already cancelled"):
        ledger.cancel_order(order["id"])


# portfolios


def test_reset_keeps_the_old_portfolio_and_starts_a_fresh_one():
    acc = account(100_000)
    buy(acc, 10, 1_000)
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 1, limit_cents=900, now=T0)
    fresh = ledger.reset_account(acc, 50_000)
    assert (fresh["name"], fresh["cash_balance_cents"]) == ("Main", 50_000)
    assert db.query("SELECT status FROM orders WHERE id = ?", (order["id"],))[0]["status"] == "CANCELLED"
    assert ledger.history(acc)["total"] == 1  # the old ledger stays readable
    with pytest.raises(Conflict, match="reset"):
        buy(acc, 1, 1_000)


def test_portfolio_names_are_unique():
    account()
    with pytest.raises(Conflict, match="already a portfolio called Main"):
        ledger.create_account(" Main ", 1_000)


def test_history_pages_newest_first_and_filters():
    acc = account(1_000_000)
    for i in range(5):
        buy(acc, 1, 1_000 + i, now=T0 + i)
    sell(acc, 2, 2_000, now=T0 + 10)
    page = ledger.history(acc, page=1, page_size=2)
    assert page["total"] == 6
    assert [t["side"] for t in page["items"]] == ["SELL", "BUY"]
    assert ledger.history(acc, page=3, page_size=2)["items"][-1]["price_cents"] == 1_000
    assert ledger.history(acc, side="SELL")["total"] == 1


def test_portfolio_values_positions_and_counts_today_from_each_fill():
    acc = account(100_000)
    buy(acc, 10, 1_000, now=T0)  # held overnight
    day_start = T0 + 86_400
    buy(acc, 5, 1_100, now=day_start + 100)  # bought today
    p = ledger.portfolio(acc, price={"AAPL": 1_200}.get, prev_close={"AAPL": 1_050}.get, day_start=day_start)
    [pos] = p["positions"]
    assert (pos["market_value_cents"], pos["unrealized_pnl_cents"]) == (18_000, 18_000 - 15_500)
    # 10 old shares 10.50 -> 12.00 (+15.00); 5 new shares 11.00 -> 12.00 (+5.00)
    assert pos["day_change_cents"] == 2_000
    assert p["total_value_cents"] == 100_000 - 15_500 + 18_000
    assert p["buying_power_cents"] == 84_500


def test_equity_curve_values_holdings_at_each_close():
    acc = account(100_000)
    buy(acc, 10, 1_000, now=T0 + 100)  # during day 2
    closes = {(T0, "AAPL"): 990, (T0 + 86_400, "AAPL"): 1_100}
    days = [(T0 - 50_000, T0), (T0 + 36_400, T0 + 86_400)]  # (bar start, close)
    curve = ledger.equity_curve(acc, days, lambda symbol, day: closes.get((day + 50_000, symbol)))
    assert curve == [100_000, 90_000 + 10 * 1_100]


def test_equity_curve_keeps_the_last_close_when_a_day_has_no_bar():
    acc = account(100_000)
    buy(acc, 10, 1_000, now=T0 + 100)
    closes = {(T0 + 86_400, "AAPL"): 1_100}  # day 3 has no bar at all
    days = [(T0 - 50_000, T0), (T0 + 36_400, T0 + 86_400), (T0 + 122_800, T0 + 172_800)]
    curve = ledger.equity_curve(acc, days, lambda symbol, day: closes.get((day + 50_000, symbol)))
    assert curve == [100_000, 90_000 + 11_000, 90_000 + 11_000]


def test_equity_curve_counts_fills_booked_out_of_time_order():
    acc = account(100_000)
    buy(acc, 1, 1_000, now=T0 + 200)
    buy(acc, 2, 1_000, now=T0 + 100)  # a catch-up fill, stamped with its earlier bar
    curve = ledger.equity_curve(acc, [(T0, T0 + 300)], lambda symbol, day: 1_000)
    assert curve == [100_000]


def split(ts, ratio, symbol="AAPL"):
    with db.tx() as conn:
        conn.execute("INSERT INTO splits (symbol, ts, ratio) VALUES (?, ?, ?)", (symbol, ts, ratio))


def test_a_split_multiplies_held_shares_and_moves_open_orders():
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    sell_order = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 5, limit_cents=1_500, now=T0)
    buy_order = ledger.place_order(acc, "AAPL", "BUY", "STOP", 3, stop_cents=1_201, now=T0)
    split(T0 + 86_400, 2.0)
    changes = ledger.apply_splits("AAPL", now=T0 + 90_000)
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": 20, "cost_basis_cents": 10_000}]
    moved = {o["id"]: o for o in ledger.orders(acc)}
    assert (moved[sell_order["id"]]["shares"], moved[sell_order["id"]]["limit_cents"]) == (10, 750)
    assert (moved[buy_order["id"]]["shares"], moved[buy_order["id"]]["stop_cents"]) == (6, 601)
    assert changes == [{"symbol": "AAPL", "account_id": acc, "split": "2-for-1", "shares_before": 10,
                        "shares_after": 20, "cash_cents": 0}]
    assert ledger.apply_splits("AAPL") == []  # each split moves the ledger once


def test_a_reverse_split_pays_the_leftover_fraction_in_cash(put_bars):
    put_bars("AAPL", [100.0], start=T0)  # Yahoo's close the day before, already on the new share count
    acc = account(100_000)
    buy(acc, 15, 1_000, now=T0 + 100)
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 5, limit_cents=900, now=T0 + 100)
    split(T0 + 86_400, 0.1)
    ledger.apply_splits("AAPL")
    # 15 old shares are 1.5 new ones: 1 is kept, the half is paid at $100 and takes a third of the cost with it
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": 1, "cost_basis_cents": 10_000}]
    assert ledger.account(acc)["cash_balance_cents"] == 100_000 - 15_000 + 5_000
    cancelled = ledger.orders(acc, "CANCELLED")[0]
    assert cancelled["id"] == order["id"] and "1-for-10" in cancelled["reason"]
    days = [(T0, T0 + 1_000), (T0 + 86_400, T0 + 87_400)]
    assert ledger.equity_curve(acc, days, lambda symbol, day: 10_000) == [100_000, 100_000]


def _fetched(at, symbol="AAPL"):
    with db.tx() as conn:
        conn.execute("INSERT INTO fetches VALUES (?, '1d', ?)", (symbol, at))


def test_a_reverse_split_values_the_fraction_per_new_share_when_bars_are_not_adjusted_yet(put_bars):
    put_bars("AAPL", [10.0], start=T0)  # still the old-count close: Yahoo hasn't re-adjusted yet
    acc = account(100_000)
    buy(acc, 15, 1_000, now=T0 + 100)
    day = T0 + 86_400
    split(day, 0.1)
    _fetched(market.session_open(day) - 600)  # bars downloaded before the open of the split day
    ledger.apply_splits("AAPL")
    # half a new share is worth $50 at the new price of $100, not $5
    assert ledger.account(acc)["cash_balance_cents"] == 100_000 - 15_000 + 5_000


def test_a_reverse_split_keeps_the_close_when_bars_were_fetched_after_the_open(put_bars):
    put_bars("AAPL", [100.0], start=T0)  # already adjusted
    acc = account(100_000)
    buy(acc, 15, 1_000, now=T0 + 100)
    day = T0 + 86_400
    split(day, 0.1)
    _fetched(market.session_open(day) + 600)
    ledger.apply_splits("AAPL")
    assert ledger.account(acc)["cash_balance_cents"] == 100_000 - 15_000 + 5_000


def test_shares_traded_after_a_split_began_stay_as_they_are():
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    buy(acc, 5, 500, now=T0 + 86_400 + 60)  # at the new price, before the app had seen the split
    split(T0 + 86_400, 2.0)
    ledger.apply_splits("AAPL")
    assert ledger.positions(acc)[0]["shares"] == 25


def test_equity_curve_counts_old_shares_on_the_new_count():
    acc = account(100_000)
    buy(acc, 10, 1_000, now=T0 + 100)
    split(T0 + 86_400, 2.0)
    ledger.apply_splits("AAPL")
    closes = {T0: 500, T0 + 86_400: 550}  # split-adjusted, as Yahoo serves them
    days = [(T0, T0 + 1_000), (T0 + 86_400, T0 + 87_400)]
    assert ledger.equity_curve(acc, days, lambda symbol, day: closes[day]) == [100_000, 101_000]


@pytest.mark.parametrize("cents, text", [(0, "$0.00"), (5, "$0.05"), (123_456_789, "$1,234,567.89"), (-1_050, "-$10.50")])
def test_money(cents, text):
    assert ledger.money(cents) == text


def test_fills_record_the_slippage_they_paid():
    acc = account()
    trade = buy(acc, 10, 1_000, costs=Costs(slippage_bps=100))
    assert (trade["price_cents"], trade["slippage_cents"]) == (1_010, 100)
    order = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 5, limit_cents=1_200, now=T0)
    filled = ledger.match("AAPL", [bar(T0 + 60, 1_250)], Costs(slippage_bps=100))[0]
    assert (filled["order_id"], filled["slippage_cents"]) == (order["id"], 0)  # limits fill at their price


def test_report_card_scores_the_trader():
    acc = account(100_000)
    fee = Costs(commission_cents=100)
    buy(acc, 10, 1_000, costs=fee, now=T0 + 100)
    sell(acc, 5, 1_200, costs=fee, now=T0 + 86_400 + 100)  # +$8.50 after costs
    sell(acc, 5, 900, costs=fee, now=T0 + 2 * 86_400 + 100)  # -$6.50
    days = [(T0 + d * 86_400, T0 + d * 86_400 + 1_000) for d in range(3)]
    closes = {T0: 1_000, T0 + 86_400: 1_200, T0 + 2 * 86_400: 900}
    card = ledger.report_card(acc, days, lambda symbol, day: closes[day])
    assert card == {"sells": 2, "wins": 1, "avg_win_cents": 850, "avg_loss_cents": -650,
                    "commission_cents": 300, "slippage_cents": 0, "time_in_market": 2 / 3, "dividends_cents": 0}
    assert ledger.max_drawdown([100_000, 99_900, 101_800, 100_200]) == 100_200 / 101_800 - 1


def test_drawdown_counts_a_fall_before_the_first_close():
    assert ledger.max_drawdown([90_000, 95_000]) == 0.0
    assert ledger.max_drawdown([90_000, 95_000], start=100_000) == 90_000 / 100_000 - 1


# short selling


def test_a_short_sale_opens_a_negative_position_backed_by_collateral():
    acc = account(100_000)
    receipt = short(acc, 10, 1_000, now=T0 + 100)
    assert (receipt["total_cents"], receipt["realized_pnl_cents"], receipt["cash_after_cents"]) == (10_000, None, 110_000)
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -10, "cost_basis_cents": -10_000}]
    p = ledger.portfolio(acc, lambda s: 1_100, lambda s: 1_000, T0)
    row = p["positions"][0]
    assert (row["avg_cost_cents"], row["market_value_cents"], row["unrealized_pnl_cents"]) == (1_000, -11_000, -1_000)
    assert (p["total_value_cents"], p["day_change_cents"]) == (99_000, -1_000)
    assert p["buying_power_cents"] == 110_000 - 15_000  # the $100.00 it brought in plus half again backs it


def test_a_short_sale_needs_half_its_value_as_margin():
    acc = account(1_000)
    before = snapshot()
    with pytest.raises(InsufficientFunds, match=r"selling short needs \$50\.00 of margin and you have \$10\.00"):
        short(acc, 10, 1_000)
    assert snapshot() == before


def test_buying_back_books_the_profit_and_frees_the_collateral():
    acc = account(100_000)
    short(acc, 10, 1_000)
    assert buy(acc, 4, 800)["realized_pnl_cents"] == 800
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -6, "cost_basis_cents": -6_000}]
    assert buy(acc, 6, 900)["realized_pnl_cents"] == 600
    assert ledger.positions(acc) == []
    p = ledger.portfolio(acc, lambda s: None, lambda s: None, T0)
    assert p["cash_cents"] == p["buying_power_cents"] == 100_000 + 10_000 - 3_200 - 5_400


def test_one_order_never_goes_from_short_to_long_or_back():
    acc = account()
    short(acc, 10, 1_000)
    with pytest.raises(NotEnoughShares, match="You're short 10 AAPL, so you can buy back up to 10"):
        buy(acc, 11, 1_000)
    with pytest.raises(NotEnoughShares, match="You don't own any AAPL"):
        sell(acc, 1, 1_000)  # a plain sell never adds to a short
    other = ledger.create_account("Other", 100_000)["id"]
    buy(other, 5, 1_000)
    with pytest.raises(NotEnoughShares, match="You own 5 AAPL: sell those before selling short"):
        ledger.execute_market(other, "AAPL", "SELL", 6, 1_000, short=True)


def test_a_short_is_bought_back_like_a_buy_stop_at_its_buy_in_price():
    acc = account(100_000)
    short(acc, 10, 1_000, now=T0)  # $150.00 of collateral is 130% of buying back at $11.54
    assert ledger.buy_in_price(-10, -10_000) == 1_154
    events = ledger.match("AAPL", [bar(T0 - 60, 2_000), bar(T0 + 60, 1_100, 1_150), bar(T0 + 120, 1_120, 1_200)])
    assert [(e["side"], e["shares"], e["price_cents"], e["realized_pnl_cents"], e["buy_in"]) for e in events] == [
        ("BUY", 10, 1_154, -1_540, True)]
    assert ledger.positions(acc) == []
    assert ledger.orders(acc, "FILLED")[0]["reason"].startswith("Forced buy-in")


def test_a_buy_in_after_a_jump_fills_at_the_open():
    acc = account(100_000)
    short(acc, 10, 1_000, now=T0)
    assert ledger.match("AAPL", [bar(T0 + 60, 1_300)])[0]["price_cents"] == 1_300


def test_a_buy_in_past_what_the_cash_can_pay_buys_back_what_it_can():
    acc = account(5_000)
    short(acc, 10, 1_000, now=T0)  # all the free cash is margin
    assert ledger.match("AAPL", [bar(T0 + 60, 2_000)])[0]["shares"] == 7
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -3, "cost_basis_cents": -3_000}]
    assert ledger.account(acc)["cash_balance_cents"] == 1_000
    assert ledger.match("AAPL", [bar(T0 + 120, 2_500)]) == []  # not a share more it can pay for


def test_a_buy_in_cancels_open_buys_of_that_symbol():
    acc = account()
    short(acc, 10, 1_000, now=T0)
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 10, limit_cents=900, now=T0)
    assert order["reserved_cents"] == 0  # the collateral it frees covers it
    ledger.match("AAPL", [bar(T0 + 60, 1_200)])
    cancelled = ledger.orders(acc, "CANCELLED")
    assert [(o["id"], o["reason"]) for o in cancelled] == [(order["id"], "The forced buy-in bought the short back.")]


def test_open_short_sale_orders_hold_their_margin():
    acc = account(100_000)
    order = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 10, limit_cents=1_000, now=T0, short=True)
    assert (order["short"], order["reserved_cents"]) == (1, 5_000)
    assert ledger.portfolio(acc, lambda s: None, lambda s: None, T0)["buying_power_cents"] == 95_000
    with pytest.raises(InsufficientFunds):
        ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 200, limit_cents=1_000, now=T0, short=True)
    assert ledger.match("AAPL", [bar(T0 + 60, 1_050)])[0]["price_cents"] == 1_050
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -10, "cost_basis_cents": -10_500}]


def test_report_card_and_equity_curve_count_shorts():
    acc = account(100_000)
    short(acc, 10, 1_000, now=T0 + 100)
    buy(acc, 10, 900, now=T0 + 86_400 + 100)
    days = [(T0, T0 + 1_000), (T0 + 86_400, T0 + 87_400)]
    closes = {T0: 950, T0 + 86_400: 900}
    card = ledger.report_card(acc, days, lambda symbol, day: closes[day])
    assert (card["sells"], card["wins"], card["avg_win_cents"], card["time_in_market"]) == (1, 1, 1_000, 0.5)
    assert ledger.equity_curve(acc, days, lambda symbol, day: closes[day]) == [100_500, 101_000]


def test_splits_move_shorts_too():
    acc = account()
    short(acc, 10, 1_000, now=T0)
    split(T0 + 86_400, 2.0)
    change = ledger.apply_splits("AAPL")[0]
    assert (change["shares_before"], change["shares_after"], change["cash_cents"]) == (-10, -20, 0)
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -20, "cost_basis_cents": -10_000}]


def test_a_reverse_split_rounds_a_short_down_and_pays_the_fraction(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account(100_000)
    short(acc, 15, 1_000, now=T0 + 100)
    split(T0 + 86_400, 0.1)
    ledger.apply_splits("AAPL")
    # 15 old shares short are 1.5 new ones: 2 are owed, and the extra half is paid at $100 as if sold short then
    assert ledger.positions(acc) == [{"symbol": "AAPL", "shares": -2, "cost_basis_cents": -20_000}]
    assert ledger.account(acc)["cash_balance_cents"] == 100_000 + 15_000 + 5_000


def test_holdings_from_before_short_selling_survive_the_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "v5.db")
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        for script in [(db.ROOT / "schema.sql").read_text(encoding="utf-8"), *db.UPGRADES[:4]]:
            conn.executescript(script)
        conn.execute("INSERT INTO accounts (name, starting_cash_cents, cash_balance_cents) VALUES ('Main', 100, 100)")
        conn.execute("INSERT INTO positions VALUES (1, 'AAPL', 3, 3000)")
        conn.commit()
    db.init()
    assert ledger.positions(1) == [{"symbol": "AAPL", "shares": 3, "cost_basis_cents": 3_000}]
    assert ledger.place_order(1, "AAPL", "SELL", "LIMIT", 3, limit_cents=1_000, now=T0)["short"] == 0


def test_a_reset_portfolio_keeps_its_short_as_a_record_without_buy_ins():
    acc = account()
    short(acc, 10, 1_000, now=T0)
    fresh = ledger.reset_account(acc, now=T0 + 10)["id"]
    assert ledger.match("AAPL", [bar(T0 + 60, 2_000)]) == []
    assert ledger.positions(acc)[0]["shares"] == -10 and ledger.positions(fresh) == []


def test_a_short_opened_during_catch_up_is_bought_back_later_in_the_same_bars():
    acc = account(100_000)
    ledger.place_order(acc, "AAPL", "SELL", "MARKET", 10, ref_price_cents=1_000, now=T0, short=True)
    events = ledger.match("AAPL", [bar(T0 + 60, 1_000), bar(T0 + 120, 1_400)])
    assert [(e["side"], e["price_cents"], e.get("buy_in", False)) for e in events] == [("SELL", 1_000, False), ("BUY", 1_400, True)]
    assert ledger.positions(acc) == []


def test_a_short_sale_that_would_not_cover_its_commission_is_refused():
    acc = account()
    with pytest.raises(ledger.LedgerError, match="wouldn't cover its"):
        short(acc, 1, 50, costs=Costs(commission_cents=100))
    with pytest.raises(ledger.LedgerError, match="wouldn't cover its"):
        ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 1, limit_cents=50, costs=Costs(commission_cents=100), now=T0, short=True)


def test_a_buy_in_cancels_open_short_sales_too():
    acc = account()
    short(acc, 10, 1_000, now=T0)
    order = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 5, limit_cents=1_300, now=T0, short=True)
    ledger.match("AAPL", [bar(T0 + 60, 1_200, 1_400)])
    assert ledger.positions(acc) == []
    assert ledger.orders(acc, "CANCELLED")[0]["id"] == order["id"]


def test_the_database_refuses_a_basis_on_the_wrong_side_of_zero():
    acc = account()
    with pytest.raises(sqlite3.IntegrityError), db.tx() as conn:
        conn.execute("INSERT INTO positions VALUES (?, 'AAPL', -1, 50)", (acc,))


# dividends

EX = market.day_start(T0 + 86_400)  # the ex-date, the day after the first trades
OPENED = market.session_open(EX)


def dividend(micro, ts=EX, symbol="AAPL", tracked_from=0):
    with db.tx() as conn:
        conn.execute("INSERT INTO dividends (symbol, ts, amount_micro) VALUES (?, ?, ?)", (symbol, ts, micro))
        conn.execute("UPDATE settings SET value = ? WHERE key = 'dividends_from'", (tracked_from,))


def cash(acc):
    return ledger.account(acc)["cash_balance_cents"]


def test_a_long_is_credited_the_dividend_rounded_down(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    dividend(257_500)  # $0.2575 a share
    change = ledger.apply_dividends("AAPL", now=OPENED + 60)
    assert change == [{"symbol": "AAPL", "account_id": acc, "shares": 10, "cash_cents": 257, "unpaid_cents": 0}]
    assert cash(acc) == 100_000 - 10_000 + 257
    assert ledger.dividends(acc)[0]["cash_cents"] == 257


def test_a_short_pays_the_dividend_rounded_up(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account()
    short(acc, 10, 1_000, now=T0)
    before = cash(acc)
    dividend(257_500)
    assert ledger.apply_dividends("AAPL", now=OPENED + 60)[0]["cash_cents"] == -258
    assert cash(acc) == before - 258


def test_a_dividend_is_applied_once(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    dividend(500_000)
    assert len(ledger.apply_dividends("AAPL", now=OPENED + 60)) == 1
    assert ledger.apply_dividends("AAPL", now=OPENED + 120) == []
    assert cash(acc) == 100_000 - 10_000 + 500
    assert count("dividend_changes") == 1


def test_only_shares_held_before_the_ex_date_open_earn_it(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    sold_on_the_day, bought_on_the_day, held = account(), ledger.create_account("B", 100_000)["id"], ledger.create_account("C", 100_000)["id"]
    buy(sold_on_the_day, 10, 1_000, now=T0)
    buy(held, 10, 1_000, now=T0)
    sell(sold_on_the_day, 10, 1_000, now=OPENED + 60)  # sold after the open: still paid, the shares were held before it
    buy(bought_on_the_day, 10, 1_000, now=OPENED + 60)  # bought after the open: not paid
    buy(held, 5, 1_000, now=OPENED + 120)  # more shares don't count either
    dividend(1_000_000)
    paid = {c["account_id"]: c["cash_cents"] for c in ledger.apply_dividends("AAPL", now=OPENED + 600)}
    assert paid == {sold_on_the_day: 1_000, held: 1_000}
    assert ledger.dividends(bought_on_the_day) == []


def test_a_short_that_covered_on_the_ex_date_still_owes_it(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account()
    short(acc, 10, 1_000, now=T0)
    buy(acc, 10, 1_000, now=OPENED + 60)
    dividend(1_000_000)
    assert ledger.apply_dividends("AAPL", now=OPENED + 600)[0]["cash_cents"] == -1_000


def test_a_short_owes_no_more_than_the_cash_it_has(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    acc = account(100_000)
    short(acc, 10, 1_000, now=T0)
    with db.tx() as conn:
        conn.execute("UPDATE accounts SET cash_balance_cents = 300 WHERE id = ?", (acc,))
    dividend(1_000_000)  # $1.00 a share: $10.00 owed
    change = ledger.apply_dividends("AAPL", now=OPENED + 60)[0]
    assert (change["cash_cents"], change["unpaid_cents"], cash(acc)) == (-300, 700, 0)


def test_replays_and_closed_portfolios_get_no_dividend(put_bars):
    put_bars("AAPL", [100.0], start=T0)
    replayed, archived = account(), ledger.create_account("B", 100_000)["id"]
    buy(replayed, 10, 1_000, now=T0)
    buy(archived, 10, 1_000, now=T0)
    with db.tx() as conn:
        conn.execute("UPDATE accounts SET replay_at = ? WHERE id = ?", (T0, replayed))
        conn.execute("UPDATE accounts SET archived_at = ? WHERE id = ?", (T0, archived))
    dividend(1_000_000)
    assert ledger.apply_dividends("AAPL", now=OPENED + 60) == []
    assert (cash(replayed), cash(archived)) == (90_000, 90_000)


@pytest.mark.parametrize("why", ["before tracking", "split", "too big", "not ex yet"])
def test_odd_dividends_never_pay(put_bars, why):
    put_bars("AAPL", [100.0], start=T0)  # the close before the ex-date is $100.00
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    dividend(150_000_000 if why == "too big" else 1_000_000, tracked_from=EX + 1 if why == "before tracking" else 0)
    if why == "split":
        split(EX, 2.0)
    now = OPENED - 60 if why == "not ex yet" else OPENED + 60
    assert ledger.apply_dividends("AAPL", now=now) == []
    assert cash(acc) == 90_000 and count("dividend_changes") == 0
    pending = db.query("SELECT applied_at FROM dividends")[0]["applied_at"]
    assert (pending is None) == (why == "not ex yet")  # one that isn't ex yet waits, the rest are settled


def test_dividends_never_create_money_and_a_second_run_changes_nothing(put_bars):
    import random

    put_bars("AAPL", [100.0], start=T0)
    rng = random.Random(7)
    for trial in range(60):
        n, micro = rng.randint(1, 500), rng.randint(1, 3_000_000)
        longer, shorter = ledger.create_account(f"L{trial}", 10_000_000)["id"], ledger.create_account(f"S{trial}", 10_000_000)["id"]
        buy(longer, n, 1_000, now=T0)
        short(shorter, n, 1_000, now=T0)
        long_before, short_before = cash(longer), cash(shorter)
        ts = EX + trial * 86_400 * 7
        dividend(micro, ts=ts)
        ledger.apply_dividends("AAPL", now=market.session_open(ts) + 60)
        once = cash(longer), cash(shorter)
        ledger.apply_dividends("AAPL", now=market.session_open(ts) + 120)
        assert (cash(longer), cash(shorter)) == once
        credit, debit = once[0] - long_before, short_before - once[1]
        assert 0 <= credit * 10_000 <= n * micro  # never more than the exact amount
        assert debit * 10_000 >= n * micro  # and a short never pays less
        assert credit <= debit
        for acc in (longer, shorter):
            with db.tx() as conn:
                conn.execute("DELETE FROM positions WHERE account_id = ?", (acc,))
                conn.execute("UPDATE accounts SET archived_at = ? WHERE id = ?", (T0, acc))
    assert all(a["cash_balance_cents"] >= 0 for a in db.query("SELECT cash_balance_cents FROM accounts"))


def test_equity_curve_and_report_card_count_dividends(put_bars):
    put_bars("AAPL", [10.0], start=T0)
    acc = account(100_000)
    buy(acc, 10, 1_000, now=T0 + 100)
    dividend(1_000_000)
    ledger.apply_dividends("AAPL", now=OPENED + 60)
    days = [(T0, T0 + 1_000), (EX, EX + 80_000)]
    curve = ledger.equity_curve(acc, days, lambda symbol, day: 1_000)
    assert curve == [100_000, 101_000]  # the $1.00 a share arrives on the ex-date's close
    assert ledger.report_card(acc, days, lambda symbol, day: 1_000)["dividends_cents"] == 1_000
    assert ledger.portfolio(acc, lambda s: 1_000, lambda s: 1_000, T0)["total_return_cents"] == 1_000

CLOSE = T0 + 3_600  # a day order's end in these tests


def day_order(acc, now=T0, limit=1_000, shares=10, **kw):
    return ledger.place_order(acc, "AAPL", "BUY", "LIMIT", shares, limit_cents=limit, now=now, expires_at=CLOSE, **kw)


def spendable(acc):
    return ledger.portfolio(acc, lambda s: None, lambda s: None, 0)["buying_power_cents"]


def test_a_good_till_cancelled_order_has_no_end():
    acc = account()
    order = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 1, limit_cents=1_000, now=T0)
    assert order["expires_at"] is None
    assert ledger.expire(T0 + 10 * 86_400) == []
    assert ledger.orders(acc)[0]["id"] == order["id"]


def test_a_day_order_ends_at_its_close_and_gives_back_what_it_held():
    acc = account(20_000)
    order = day_order(acc)
    assert spendable(acc) == 10_000
    assert ledger.expire(CLOSE - 1) == []
    ended = ledger.expire(CLOSE)
    assert [(o["id"], o["status"], o["closed_at"], o["reason"]) for o in ended] == [
        (order["id"], "CANCELLED", CLOSE, ledger.EXPIRED)]
    assert ledger.orders(acc) == [] and ledger.orders(acc, "CANCELLED")[0]["reason"] == ledger.EXPIRED
    assert spendable(acc) == 20_000
    day_order(acc, limit=2_000)  # the cash is free again


def test_ending_day_orders_twice_changes_nothing():
    acc = account()
    day_order(acc)
    assert len(ledger.expire(CLOSE)) == 1
    before = snapshot()
    assert ledger.expire(CLOSE + 100) == []
    assert snapshot() == before


def test_an_order_whose_price_was_reached_before_the_close_fills_instead_of_ending():
    acc = account()
    order = day_order(acc, limit=1_000)
    events = ledger.match("AAPL", [bar(T0 + 600, 1_100, 1_100, 950)])
    assert [e["order_id"] for e in events] == [order["id"]]
    assert ledger.expire(CLOSE) == []
    assert ledger.orders(acc, "FILLED")[0]["id"] == order["id"]


def test_a_price_reached_only_after_the_close_doesnt_fill_a_day_order():
    acc = account()
    day_order(acc, limit=1_000)
    assert ledger.match("AAPL", [bar(CLOSE, 900), bar(CLOSE + 60, 900)]) == []  # catching up on a later day
    assert len(ledger.expire(CLOSE + 7_200)) == 1
    assert ledger.positions(acc) == []


def test_ending_day_orders_can_be_limited_to_some_symbols():
    acc = account()
    day_order(acc)
    ledger.place_order(acc, "MSFT", "BUY", "LIMIT", 1, limit_cents=1_000, now=T0, expires_at=CLOSE)
    assert [o["symbol"] for o in ledger.expire(CLOSE, symbols={"MSFT"})] == ["MSFT"]
    assert [o["symbol"] for o in ledger.orders(acc)] == ["AAPL"]
    assert ledger.expire(CLOSE, symbols=set()) == []


def test_cancelling_an_order_that_already_ended_says_so():
    acc = account()
    order = day_order(acc)
    ledger.expire(CLOSE)
    with pytest.raises(Conflict, match="already cancelled"):
        ledger.cancel_order(order["id"])


def test_an_order_cannot_start_after_its_own_end():
    acc = account()
    with pytest.raises(ledger.LedgerError, match="already be over"):
        day_order(acc, now=CLOSE)
    assert count("orders") == 0


def test_a_split_keeps_a_day_orders_end_and_leaves_ended_ones_alone():
    acc = account()
    buy(acc, 10, 1_000, now=T0)
    live = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 5, limit_cents=1_500, now=T0, expires_at=CLOSE)
    gone = ledger.place_order(acc, "AAPL", "SELL", "LIMIT", 5, limit_cents=1_600, now=T0, expires_at=T0 + 10)
    ledger.expire(T0 + 10)
    split(T0 + 86_400, 2.0)
    ledger.apply_splits("AAPL", now=T0 + 90_000)
    moved = ledger.orders(acc)[0]
    assert (moved["id"], moved["shares"], moved["limit_cents"], moved["expires_at"]) == (live["id"], 10, 750, CLOSE)
    ended = ledger.orders(acc, "CANCELLED")[0]
    assert (ended["id"], ended["shares"], ended["limit_cents"]) == (gone["id"], 5, 1_600)


def test_a_forced_buy_in_leaves_ended_day_orders_as_they_were():
    acc = account(100_000)
    short(acc, 10, 1_000, now=T0)
    ended = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 1, limit_cents=500, now=T0 + 1, expires_at=T0 + 5)
    ledger.expire(T0 + 5)
    waiting = ledger.place_order(acc, "AAPL", "BUY", "LIMIT", 1, limit_cents=400, now=T0 + 6, expires_at=CLOSE)
    ledger.match("AAPL", [bar(T0 + 60, 1_400)])
    assert ledger.positions(acc) == []
    by_id = {o["id"]: o for o in ledger.orders(acc, "CANCELLED")}
    assert by_id[ended["id"]]["reason"] == ledger.EXPIRED
    assert by_id[waiting["id"]]["reason"] == "The forced buy-in bought the short back."


def test_a_reset_leaves_day_orders_cancelled_with_the_reset_as_the_reason():
    acc = account()
    day_order(acc)
    ledger.reset_account(acc, now=T0 + 10)
    assert ledger.orders(acc, "CANCELLED")[0]["reason"] == "The portfolio was reset."
    assert ledger.expire(CLOSE) == []


def test_orders_from_before_day_orders_survive_the_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "v6.db")
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        for script in [(db.ROOT / "schema.sql").read_text(encoding="utf-8"), *db.UPGRADES[:5]]:
            conn.executescript(script)
        conn.execute("INSERT INTO accounts (name, starting_cash_cents, cash_balance_cents) VALUES ('Main', 100000, 100000)")
        conn.execute("INSERT INTO orders (account_id, symbol, side, type, shares, limit_cents, created_at)"
                     " VALUES (1, 'AAPL', 'BUY', 'LIMIT', 1, 1000, 5)")
        conn.commit()
    db.init()
    assert [o["expires_at"] for o in ledger.orders(1)] == [None]
    assert ledger.expire(T0 * 2) == []
