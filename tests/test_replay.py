import pytest
from fastapi.testclient import TestClient

from papertrader import api, db, ledger, market, replay
from papertrader.ledger import LedgerError

START, DAY = 1_600_000_000, 86_400


@pytest.fixture
def aapl(put_bars):
    put_bars("AAPL", [100.0 + i for i in range(30)], start=START)  # $100.00, $101.00, ... one a day


def test_a_replay_sees_only_the_days_up_to_its_clock(aapl):
    s = replay.start("AAPL", START + 5 * DAY, 100_000)
    assert (s["clock"], s["days_played"], s["days_left"]) == (START + 5 * DAY, 0, 24)
    assert s["portfolio"]["total_value_cents"] == 100_000
    assert ledger.accounts() == []  # replays stay out of the live portfolio list
    assert [r["id"] for r in ledger.replays()] == [s["account"]["id"]]


def test_a_market_order_fills_at_the_next_open_and_values_at_the_clock(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.order(acc, "BUY", "MARKET", 10)
    assert replay.step(acc)[0]["price_cents"] == 10_100  # day 2 opens at $101
    replay.order(acc, "SELL", "LIMIT", 10, limit_cents=10_500)
    replay.step(acc, 3)  # $102, $103, $104: not yet
    assert ledger.orders(acc)[0]["status"] == "OPEN"
    fills = replay.step(acc, 5)
    assert [f["price_cents"] for f in fills] == [10_500]
    s = replay.state(acc)
    assert s["days_played"] == 9 and s["portfolio"]["cash_cents"] == 1_000_000 + 4_000
    assert s["report"]["sells"] == 1 and s["report"]["wins"] == 1
    assert s["report"]["benchmark_return"] == pytest.approx(109 / 100 - 1)


def test_live_prices_never_fill_a_replay_order(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.order(acc, "BUY", "LIMIT", 1, limit_cents=9_000)
    assert ledger.match("AAPL", [{"ts": START + 99 * DAY, "open": 8_000, "high": 8_000, "low": 8_000, "close": 8_000}]) == []
    with pytest.raises(LedgerError):
        ledger.live_only(acc)


def test_a_split_leaves_replays_alone(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.order(acc, "BUY", "MARKET", 10)
    replay.step(acc)
    with db.tx() as conn:  # a split the live portfolios have to follow; replay prices are already adjusted
        conn.execute("INSERT INTO splits (symbol, ts, ratio) VALUES ('AAPL', ?, 2.0)", (START + 20 * DAY,))
    ledger.apply_splits("AAPL")
    assert ledger.positions(acc)[0]["shares"] == 10


def test_the_replay_scores_the_models_out_of_sample_calls_for_the_same_days(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    with db.tx() as conn:
        conn.execute("INSERT INTO models (id, symbol, interval, params, metrics, active) VALUES (1, 'AAPL', '1d', '{}', '{}', 1)")
        conn.executemany("INSERT INTO predictions VALUES (1, ?, ?, 0.5, 'BUY')",
                         [(START, "BUY"), (START + DAY, "SELL"), (START + 2 * DAY, "BUY")])
    replay.step(acc, 2)  # the third call's next close is still in the future
    followed = replay.state(acc)["report"]["model"]
    assert followed["days"] == 2 and followed["return"] == pytest.approx(101 / 100 - 1)


def test_replay_api(aapl, monkeypatch):
    monkeypatch.setattr(market, "needs_refresh", lambda *args, **kwargs: False)
    with TestClient(api.create_app(run_worker=False), base_url="http://127.0.0.1") as client:
        started = client.post("/replays", json={"symbol": "aapl", "start": START + 3 * DAY}).json()
        acc = started["account"]["id"]
        chart = client.get("/market/AAPL/chart", params={"until": started["clock"], "range": "all", "account_id": acc}).json()
        assert chart["bars"]["t"][-1] == started["clock"] and not chart["forming"]
        assert client.post(f"/replays/{acc}/orders", json={"side": "BUY", "type": "MARKET", "shares": 2}).status_code == 201
        stepped = client.post(f"/replays/{acc}/step", json={"days": 1}).json()
        assert stepped["fills"][0]["shares"] == 2 and stepped["state"]["days_played"] == 1
        live_order = {"account_id": acc, "symbol": "AAPL", "side": "BUY", "shares": 1}
        assert client.post("/orders/execute", json=live_order).status_code == 400
        assert client.delete(f"/replays/{acc}").status_code == 204
        assert client.get("/replays").json() == []


def test_a_replay_order_has_the_same_limits_as_a_live_one(aapl, monkeypatch):
    monkeypatch.setattr(market, "needs_refresh", lambda *args, **kwargs: False)
    with TestClient(api.create_app(run_worker=False), base_url="http://127.0.0.1") as client:
        acc = client.post("/replays", json={"symbol": "AAPL", "start": START}).json()["account"]["id"]
        client.post(f"/replays/{acc}/orders", json={"side": "BUY", "type": "MARKET", "shares": 1})
        client.post(f"/replays/{acc}/step", json={"days": 1})
        huge = client.post(f"/replays/{acc}/orders", json={"side": "SELL", "type": "LIMIT", "shares": 1, "limit_cents": 10**19})
        assert huge.status_code == 422
        assert client.post(f"/replays/{acc}/orders", json={"side": "BUY", "type": "MARKET", "shares": 10**8}).status_code == 422


def test_a_short_in_a_replay_is_bought_back_when_its_buy_in_price_comes(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.order(acc, "SELL", "MARKET", 10, short=True)
    assert replay.step(acc)[0]["price_cents"] == 10_100
    fills = replay.step(acc, 20)  # $151.50 of collateral is 130% of buying back at $116.54; day 17 opens at $117
    assert [(f["price_cents"], f.get("buy_in")) for f in fills] == [(11_700, True)]
    assert replay.state(acc)["portfolio"]["positions"] == []


def test_closing_a_replay_leaves_live_portfolios_alone(aapl):
    live = ledger.create_account("Main", 1_000_000)["id"]
    order = ledger.place_order(live, "AAPL", "BUY", "LIMIT", 1, limit_cents=9_000)
    with pytest.raises(ledger.NotFound):
        ledger.archive_replay(live)
    assert ledger.orders(live)[0]["id"] == order["id"]
    assert ledger.account(live)["archived_at"] is None


def test_a_closed_replay_cannot_be_stepped(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    ledger.archive_replay(acc)
    with pytest.raises(ledger.Conflict):
        replay.step(acc)
    assert replay.state(acc)["clock"] == START


def test_closing_a_replay_twice_keeps_the_first_close_time(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    ledger.archive_replay(acc, now=111)
    ledger.archive_replay(acc, now=222)
    assert ledger.account(acc)["archived_at"] == 111


def test_a_replay_whose_prices_are_gone_says_so(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    with db.tx() as conn:
        conn.execute("DELETE FROM bars WHERE symbol = 'AAPL'")
    with pytest.raises(ledger.Conflict, match="gone"):
        replay.order(acc, "BUY", "MARKET", 1)
    with pytest.raises(ledger.Conflict, match="gone"):
        replay.state(acc)


def test_a_day_order_in_a_replay_ends_at_the_close_of_the_next_day_played(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    kept = replay.order(acc, "BUY", "LIMIT", 1, limit_cents=5_000)
    day = replay.order(acc, "BUY", "LIMIT", 1, limit_cents=5_000, day=True)
    assert day["expires_at"] == market.session_close(START + DAY) and kept["expires_at"] is None
    replay.step(acc)
    assert [o["id"] for o in ledger.orders(acc)] == [kept["id"]]
    ended = ledger.orders(acc, "CANCELLED")[0]
    assert (ended["id"], ended["reason"], ended["closed_at"]) == (day["id"], ledger.EXPIRED, day["expires_at"])
    assert [o["id"] for o in replay.state(acc)["orders"]] == [kept["id"]]


def test_a_day_order_in_a_replay_fills_when_its_price_is_reached_that_day(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    order = replay.order(acc, "SELL", "LIMIT", 1, limit_cents=10_100, day=True, short=True)  # day 2 opens at $101
    assert [f["order_id"] for f in replay.step(acc)] == [order["id"]]
    assert ledger.orders(acc, "CANCELLED") == []


def test_a_replay_day_order_ends_after_a_gap_in_the_bars(put_bars):
    put_bars("AAPL", [100.0, 101.0], start=START)
    put_bars("AAPL", [102.0], start=START + 4 * DAY)  # a long weekend
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.step(acc)
    day = replay.order(acc, "BUY", "LIMIT", 1, limit_cents=5_000, day=True)
    assert day["expires_at"] == market.session_close(START + 4 * DAY)
    replay.step(acc)
    assert ledger.orders(acc) == [] and len(ledger.orders(acc, "CANCELLED")) == 1


def test_a_replay_day_order_on_the_last_day_played_still_gets_an_end(aapl):
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.step(acc, 29)
    order = replay.order(acc, "BUY", "LIMIT", 1, limit_cents=5_000, day=True)
    assert order["expires_at"] > market.session_close(START + 29 * DAY)


def test_stepping_a_replay_never_ends_a_live_day_order(aapl):
    live = ledger.create_account("Live", 100_000)["id"]
    now = market.session_close(START)
    ledger.place_order(live, "AAPL", "BUY", "LIMIT", 1, limit_cents=5_000, now=now - 60, expires_at=now + 3_600)
    acc = replay.start("AAPL", START, 1_000_000)["account"]["id"]
    replay.step(acc, 3)
    assert len(ledger.orders(live)) == 1
