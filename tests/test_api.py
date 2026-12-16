import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from papertrader import api, db, discover, ledger, market


def walk(n=400, seed=0):
    rng = np.random.default_rng(seed)
    return list(150 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))), list(rng.integers(1_000_000, 2_000_000, n))


@pytest.fixture
def app(monkeypatch, put_bars):
    def offline(*args, **kwargs):
        raise AssertionError("tests never call Yahoo")

    monkeypatch.setattr(market, "needs_refresh", lambda *args, **kwargs: False)
    monkeypatch.setattr(market, "refresh", offline)
    monkeypatch.setattr(market, "intraday", offline)
    monkeypatch.setattr(market, "check_splits", lambda symbol: None)
    put_bars("AAPL", *walk())
    application = api.create_app(run_worker=False)
    application.state.worker.fresh_price = lambda symbol: 15_000  # a live $150.00
    application.state.worker.submit = lambda *args: None
    return application


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def open_account(client, cash=100_000):
    return client.post("/accounts", json={"name": "Main", "starting_cash_cents": cash}).json()["id"]


def market_order(client, acc, shares, side="BUY"):
    return client.post("/orders/execute", json={"account_id": acc, "symbol": "aapl", "side": side, "shares": shares})


def test_a_buy_shows_up_in_the_portfolio_and_the_history(client):
    acc = open_account(client, 1_000_000)
    receipt = market_order(client, acc, 10)
    assert receipt.status_code == 200
    assert (receipt.json()["total_cents"], receipt.json()["cash_after_cents"]) == (150_000, 850_000)
    portfolio = client.get(f"/portfolio/{acc}").json()
    assert (portfolio["cash_cents"], portfolio["positions"][0]["shares"]) == (850_000, 10)
    history = client.get(f"/portfolio/{acc}/history").json()
    assert (history["total"], history["items"][0]["type"]) == (1, "MARKET")


def test_a_refused_order_explains_itself(client):
    acc = open_account(client, 100_000)
    refused = market_order(client, acc, 7)
    assert refused.status_code == 400
    assert refused.json() == {"detail": "Not enough cash: this order needs $1,050.00 and you have $1,000.00.",
                              "code": "insufficient_funds"}


def test_market_orders_wait_for_the_open_unless_practising(app, client):
    app.state.worker.fresh_price = lambda symbol: None  # market closed
    acc = open_account(client)
    queued = market_order(client, acc, 2)
    assert queued.status_code == 202
    assert (queued.json()["status"], queued.json()["queued"]) == ("OPEN", True)
    client.put("/settings", json={"practice_mode": True})
    filled = market_order(client, acc, 1)
    assert filled.status_code == 200
    assert filled.json()["practice"] is True


def test_requests_addressed_to_other_hosts_are_refused(app):
    with TestClient(app, base_url="http://evil.example") as c:
        assert c.get("/health").status_code == 400


def test_other_sites_cannot_listen_to_live_updates(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("ws://127.0.0.1/ws", headers={"origin": "http://evil.example"}) as ws:
            ws.receive_json()
    assert refused.value.code == 1008  # turned away by the origin check, not the host check
    with client.websocket_connect("ws://127.0.0.1/ws", headers={"origin": "http://127.0.0.1:5173"}) as ws:
        assert ws.receive_json()["type"] == "hello"


def test_live_events_keep_their_kind_and_carry_the_order_type(client):
    acc = open_account(client, 1_000_000)
    with client.websocket_connect("ws://127.0.0.1/ws", headers={"origin": "http://127.0.0.1:5173"}) as ws:
        assert ws.receive_json()["type"] == "hello"
        body = {"account_id": acc, "symbol": "AAPL", "side": "BUY", "type": "LIMIT", "shares": 1, "limit_cents": 10_000}
        placed = client.post("/orders", json=body).json()
        placed_event = ws.receive_json()
        client.delete(f"/orders/{placed['id']}")
        cancelled_event = ws.receive_json()
        assert market_order(client, acc, 2).status_code == 200
        fill_event = ws.receive_json()
    assert (placed_event["type"], placed_event["order_type"], placed_event["id"]) == ("order", "LIMIT", placed["id"])
    assert (cancelled_event["type"], cancelled_event["order_type"], cancelled_event["status"]) == ("order", "LIMIT", "CANCELLED")
    assert (fill_event["type"], fill_event["order_type"], fill_event["shares"]) == ("fill", "MARKET", 2)


def test_other_sites_cannot_change_anything(client):
    # a page elsewhere can still fire a plain POST at this computer, even if it can't read the answer
    refused = client.post("/models/runs/1/activate", headers={"origin": "http://evil.example"})
    assert refused.status_code == 403
    assert client.post("/models/runs/1/activate", headers={"origin": "http://127.0.0.1:5173"}).json()["code"] == "model"


def test_the_signal_comes_with_its_reasons_and_record(client):
    signal = client.get("/market/AAPL/signal").json()
    assert signal["signal"] in ("BUY", "HOLD", "SELL")
    assert 0 <= signal["confidence"] <= 1
    assert set(signal["indicators"]) == {"rsi", "ema_spread", "vol_z", "pct_b", "bb_width"}
    assert signal["model"]["summary"]["verdict"]
    assert signal["live_record"] == {"n": 0, "right": 0}
    assert isinstance(signal["clear"], bool) and 0 <= signal["base_rate"] <= 1
    listed = client.post("/watchlist", json={"symbol": "AAPL"}).json()
    assert listed["signal"]["clear"] == signal["clear"]


def test_limit_orders_wait_and_can_be_cancelled_once(client):
    acc = open_account(client)
    body = {"account_id": acc, "symbol": "AAPL", "side": "BUY", "type": "LIMIT", "shares": 1, "limit_cents": 10_000}
    order = client.post("/orders", json=body).json()
    assert client.get("/orders", params={"account_id": acc}).json()[0]["id"] == order["id"]
    assert client.delete(f"/orders/{order['id']}").json()["status"] == "CANCELLED"
    assert client.delete(f"/orders/{order['id']}").status_code == 409


def test_an_order_on_a_split_day_sees_the_new_share_count(app, client, monkeypatch):
    acc = open_account(client, cash=1_000_000)
    ledger.execute_market(acc, "AAPL", "BUY", 10, 30_000, now=int(time.time()) - 3 * 86_400)

    def yahoo_marks_a_split(symbol):
        with db.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO splits (symbol, ts, ratio) VALUES (?, ?, 2.0)",
                         (symbol, market.day_start(time.time())))

    monkeypatch.setattr(market, "check_splits", yahoo_marks_a_split)
    monkeypatch.setattr(market, "session", lambda now=None: "regular")
    assert market_order(client, acc, 15, side="SELL").status_code == 200  # 10 old shares are 20 new ones
    assert ledger.positions(acc)[0]["shares"] == 5


def test_settings_are_checked(client):
    assert client.put("/settings", json={"slippage_bps": -1}).status_code == 422
    assert client.put("/settings", json={"nonsense": 1}).status_code == 422
    assert client.put("/settings", json={"theme": "dark"}).json()["theme"] == "dark"
    assert client.put("/settings", json={"commission_cents": None}).json()["commission_cents"] == 0


def test_chart_and_lab_settings_have_a_size_cap(client):
    assert client.put("/settings", json={"chart": {"x": "a" * 30_000}}).status_code == 422
    assert client.put("/settings", json={"lab": {"x": "a" * 30_000}}).status_code == 422
    assert client.put("/settings", json={"chart": {"x": 1}}).status_code == 200


def test_chart_lines_up_with_its_bars(client):
    acc = open_account(client)
    market_order(client, acc, 1)
    chart = client.get("/market/AAPL/chart", params={"range": "all", "account_id": acc}).json()
    n = len(chart["bars"]["t"])
    assert n == 400 and all(len(line) == n for line in chart["lines"].values())
    assert chart["lines"]["rsi"][0] is None  # still warming up
    assert chart["fills"][0]["t"] in chart["bars"]["t"]
    assert chart["position"]["shares"] == 1
    weekly = client.get("/market/AAPL/chart", params={"interval": "1w", "range": "all"}).json()
    assert 55 <= len(weekly["bars"]["t"]) <= 60
    assert client.get("/market/AAPL/chart", params={"ma1": "wma:5"}).status_code == 422
    assert client.get("/market/AAPL/chart", params={"rsi": "0.5"}).status_code == 422
    assert client.get("/market/AAPL/chart", params={"bb": "20:0.5"}).status_code == 200


def test_chart_adds_the_bar_still_forming(app, client):
    last = client.get("/market/AAPL/chart", params={"range": "all"}).json()["bars"]["t"][-1]
    session = last + 86_400 + 13 * 3_600 + 30 * 60  # next day, 09:30 New York (UTC-4)
    app.state.worker.minutes["AAPL"] = {session: [15_000, 15_100, 14_900, 15_050, 1_000],
                                       session + 60: [15_050, 15_200, 15_000, 15_150, 2_000]}
    chart = client.get("/market/AAPL/chart", params={"range": "all"}).json()
    assert chart["forming"] is True
    assert (chart["bars"]["h"][-1], chart["bars"]["c"][-1], chart["bars"]["v"][-1]) == (15_200, 15_150, 3_000)


def test_minute_chart_adds_the_streamed_minutes_to_yahoos(app, client, monkeypatch):
    opened = 1_792_416_600  # Monday 2026-10-19, 09:30 New York
    yahoo = [{"ts": opened + 60 * i, "open": 15_000, "high": 15_010, "low": 14_990, "close": 15_000 + i, "volume": 500}
             for i in range(3)]
    five_minute = [{"ts": opened, "open": 15_000, "high": 15_010, "low": 14_990, "close": 15_002, "volume": 1_500}]
    monkeypatch.setattr(market, "intraday", lambda symbols, period, interval: {"AAPL": yahoo if interval == "1m" else five_minute})
    worker = app.state.worker
    worker.minutes["AAPL"] = {opened + 120: [15_002, 15_050, 15_000, 15_040, 100], opened + 180: [15_040, 15_060, 15_030, 15_055, 80]}
    worker.market_live = lambda: True
    chart = client.get("/market/AAPL/chart", params={"interval": "1m", "range": "1d"}).json()
    assert chart["bars"]["t"] == [opened, opened + 60, opened + 120, opened + 180]
    assert chart["bars"]["c"][2:] == [15_040, 15_055]  # the stream wins for the minutes it has seen
    assert chart["bars"]["v"][2] == 500  # but never with less volume than Yahoo counted
    assert (chart["forming"], chart["calls"]) == (True, [])
    five = client.get("/market/AAPL/chart", params={"interval": "5m", "range": "5d"}).json()
    assert five["bars"]["t"] == [opened]  # every minute so far falls in the 09:30 bar
    # Yahoo saw the 09:30 open; the stream has the newest price and a higher high
    assert (five["bars"]["o"], five["bars"]["h"], five["bars"]["c"], five["bars"]["v"]) == ([15_000], [15_060], [15_055], [1_500])
    assert client.get("/market/AAPL/chart", params={"interval": "1m", "range": "1y"}).status_code == 422


def test_history_downloads_as_csv(client):
    acc = open_account(client)
    market_order(client, acc, 2)
    sheet = client.get(f"/portfolio/{acc}/history.csv")
    assert sheet.headers["content-disposition"] == 'attachment; filename="paper-trader-main.csv"'
    row = sheet.text.splitlines()[1].split(",")
    assert row[1:6] == ["AAPL", "BUY", "MARKET", "2", "150.00"]


def test_dividends_are_listed_and_in_the_csv(client):
    acc = open_account(client, 1_000_000)
    market_order(client, acc, 10)
    ex = market.day_start(int(time.time()) + 86_400)
    with db.tx() as conn:
        conn.execute("INSERT INTO dividend_changes VALUES (?, 'AAPL', ?, 10, 257500, 257, 0)", (acc, ex))
    assert client.get(f"/portfolio/{acc}/dividends").json() == [
        {"account_id": acc, "symbol": "AAPL", "ts": ex, "shares": 10, "amount_micro": 257_500, "cash_cents": 257, "unpaid_cents": 0}]
    rows = client.get(f"/portfolio/{acc}/history.csv").text.splitlines()
    assert rows[-1].split(",")[1:] == ["AAPL", "DIVIDEND", "", "10", "0.2575", "", "2.57", "", ""]
    assert client.get("/portfolio/999/dividends").status_code == 404


def test_removing_from_the_watchlist_stops_streaming_it(client, app):
    assert client.post("/watchlist", json={"symbol": "AAPL"}).status_code == 201
    assert "AAPL" in app.state.worker.watched
    assert client.delete("/watchlist/AAPL").status_code == 204
    assert "AAPL" not in app.state.worker.watched


def test_watchlist_keeps_its_order(client, put_bars):
    put_bars("MSFT", *walk(seed=1))
    for symbol in ("aapl", "msft"):
        assert client.post("/watchlist", json={"symbol": symbol}).status_code == 201
    assert [i["symbol"] for i in client.put("/watchlist", json={"symbols": ["MSFT", "AAPL"]}).json()] == ["MSFT", "AAPL"]


def test_report_card_sums_up_the_traders_record(client):
    acc = open_account(client)
    market_order(client, acc, 2)
    market_order(client, acc, 1, side="SELL")
    card = client.get(f"/portfolio/{acc}/report").json()
    assert (card["sells"], card["wins"], card["commission_cents"]) == (1, 0, 0)  # bought and sold at the same price
    assert card["model"] == {"return": 0.0, "days": 0}
    assert card["since"] is None and card["time_in_market"] is None  # no close yet to measure from


def test_equity_curve_starts_at_100(client):
    acc = open_account(client)
    assert client.get(f"/portfolio/{acc}/equity").json()["equity_index"][0] == 100


def test_selling_short_takes_its_flag(client):
    acc = open_account(client, 1_000_000)
    plain = market_order(client, acc, 10, side="SELL")
    assert plain.status_code == 400 and "Sell short" in plain.json()["detail"]
    body = {"account_id": acc, "symbol": "aapl", "side": "SELL", "shares": 10, "short": True}
    assert client.post("/orders/execute", json=body).status_code == 200
    held = client.get(f"/portfolio/{acc}").json()
    assert (held["positions"][0]["shares"], held["buying_power_cents"]) == (-10, 1_000_000 + 150_000 - 225_000)


def test_a_reset_portfolio_cannot_be_the_active_one(client):
    acc = open_account(client)
    client.post(f"/accounts/{acc}/reset", json={"starting_cash_cents": 50_000})
    assert client.put("/settings", json={"account_id": acc}).status_code == 409


def test_equity_index_survives_a_portfolio_that_starts_at_zero(client, monkeypatch):
    acc = open_account(client)
    monkeypatch.setattr(ledger, "equity_curve", lambda *a: [0, 0])
    body = client.get(f"/portfolio/{acc}/equity").json()
    assert body["equity_index"][0] is None


def test_report_card_survives_a_portfolio_that_starts_at_zero(client, put_bars, monkeypatch):
    put_bars("SPY", *walk())
    acc = open_account(client)
    with db.tx() as conn:
        conn.execute("UPDATE accounts SET created_at = 0 WHERE id = ?", (acc,))
    monkeypatch.setattr(ledger, "equity_curve", lambda acct, days, close_on: [0] * len(days))
    res = client.get(f"/portfolio/{acc}/report")
    assert res.status_code == 200 and res.json()["return"] is None


def test_discover_serves_the_curated_list_with_its_categories(client, monkeypatch):
    closes = pd.DataFrame({("AAPL", f): [10.0, 11.0] for f in ("Open", "High", "Low", "Close", "Volume")},
                          index=pd.bdate_range("2026-01-01", periods=2))
    monkeypatch.setattr(discover, "_download", lambda symbols: closes)
    discover._kept.update(at=0.0, items=[])
    body = client.get("/discover").json()
    assert [i["symbol"] for i in body["items"]] == ["AAPL"]
    assert body["items"][0]["categories"] == ["tech"]
    assert body["categories"][0]["id"] == "tech"


def test_ids_too_big_for_the_database_are_refused_not_crashed(client):
    big = 10**20
    for method, url in [
        ("get", f"/portfolio/{big}"),
        ("get", "/portfolio/1/history?page=4611686018427387904&page_size=500"),
        ("get", f"/orders?account_id={big}"),
        ("delete", f"/orders/{big}"),
        ("get", f"/replays/{big}"),
        ("get", f"/models/runs/{big}"),
        ("get", f"/market/AAPL/chart?account_id={big}"),
        ("get", f"/market/AAPL/chart?until={big}"),
    ]:
        assert getattr(client, method)(url).status_code in (404, 422), url
    r = client.post("/orders/execute", json={"account_id": big, "symbol": "AAPL", "side": "BUY", "shares": 1})
    assert r.status_code == 422


def test_a_good_for_the_day_order_says_when_it_ends_and_gtc_is_the_default(client):
    acc = open_account(client)
    body = {"account_id": acc, "symbol": "AAPL", "side": "BUY", "type": "LIMIT", "shares": 1, "limit_cents": 10_000}
    plain = client.post("/orders", json=body).json()
    day = client.post("/orders", json={**body, "time_in_force": "DAY"}).json()
    assert plain["expires_at"] is None
    assert day["expires_at"] == market.next_close(int(time.time()))
    assert client.post("/orders", json={**body, "time_in_force": "FOREVER"}).status_code == 422
    listed = {o["id"]: o["expires_at"] for o in client.get("/orders", params={"account_id": acc}).json()}
    assert listed == {plain["id"]: None, day["id"]: day["expires_at"]}


def test_a_queued_market_order_can_be_good_for_the_day_and_an_instant_one_ignores_it(app, client):
    acc = open_account(client)
    body = {"account_id": acc, "symbol": "AAPL", "side": "BUY", "shares": 1, "time_in_force": "DAY"}
    assert client.post("/orders/execute", json=body).status_code == 200
    app.state.worker.fresh_price = lambda symbol: None  # market closed
    queued = client.post("/orders/execute", json=body)
    assert queued.status_code == 202 and queued.json()["expires_at"] == market.next_close(int(time.time()))


def test_a_replay_order_can_be_good_for_the_day(client):
    acc = client.post("/replays", json={"symbol": "AAPL", "start": 1_600_000_000}).json()["account"]["id"]
    body = {"side": "BUY", "type": "LIMIT", "shares": 1, "limit_cents": 100}
    kept = client.post(f"/replays/{acc}/orders", json=body).json()
    day = client.post(f"/replays/{acc}/orders", json={**body, "time_in_force": "DAY"}).json()
    assert kept["expires_at"] is None and day["expires_at"] is not None
    state = client.post(f"/replays/{acc}/step", json={}).json()["state"]
    assert [o["id"] for o in state["orders"]] == [kept["id"]]
    ended = client.get("/orders", params={"account_id": acc, "status": "CANCELLED"}).json()
    assert [(o["id"], o["reason"]) for o in ended] == [(day["id"], ledger.EXPIRED)]
