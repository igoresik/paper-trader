import json
import logging

import pytest
from fastapi.testclient import TestClient

from papertrader import api, reports, settings


@pytest.fixture(autouse=True)
def fresh_reports(monkeypatch):
    reports._seen.clear()
    sent = []
    # the real sender runs in a thread; run it inline so a test can read what would have gone out
    monkeypatch.setattr(reports, "_send", lambda properties: sent.append(properties))
    monkeypatch.setattr(reports.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    return sent


@pytest.fixture
def client():
    with TestClient(api.create_app(run_worker=False), base_url="http://127.0.0.1") as c:
        yield c


def boom():
    raise ValueError("secret AAPL 1234.56")


def caught():
    try:
        boom()
    except ValueError as error:
        return error


def test_reports_are_off_until_switched_on(fresh_reports):
    assert settings.get()["send_error_reports"] is False
    reports.report(caught())
    assert fresh_reports == []


def test_a_report_has_the_type_and_places_but_no_message(fresh_reports):
    settings.update({"send_error_reports": True})
    reports.report(caught())
    [properties] = fresh_reports
    [exception] = properties["$exception_list"]
    assert exception["type"] == "ValueError" and exception["value"] == ""
    text = json.dumps(properties)
    assert "AAPL" not in text and "1234.56" not in text
    assert all("\\" not in f["filename"] and ":" not in f["filename"] for f in exception["stacktrace"]["frames"])
    assert exception["stacktrace"]["frames"][-1]["function"] == "boom"


def test_the_same_error_is_sent_once_and_the_total_is_capped(fresh_reports):
    settings.update({"send_error_reports": True})
    error = caught()
    reports.report(error)
    reports.report(error)
    assert len(fresh_reports) == 1
    for line in range(100):
        reports._allowed(("x", line))
    reports.report(RuntimeError("late"))
    assert len(fresh_reports) == 1


def test_paths_inside_the_install_folder_are_cut_short():
    assert reports._place(r"C:\Users\Someone\AppData\Local\Programs\PaperTrader\_internal\papertrader\ledger.py") == "papertrader/ledger.py"
    assert reports._place("/home/someone/venv/lib/python3.15/site-packages/yfinance/base.py") == "site-packages/yfinance/base.py"
    assert reports._place(r"C:\Users\Someone\stuff\other.py") == "other.py"


def test_logged_errors_are_reported(fresh_reports):
    settings.update({"send_error_reports": True})
    reports.install()
    try:
        boom()
    except ValueError:
        logging.getLogger("papertrader").exception("it broke")
    assert len(fresh_reports) == 1


def test_the_window_endpoint_follows_the_setting(client, fresh_reports):
    body = {"name": "TypeError", "message": "x is undefined", "source": "http://127.0.0.1:8765/assets/index-abc.js", "line": 3, "column": 9}
    assert client.post("/report-error", json=body).status_code == 204
    assert fresh_reports == []
    client.put("/settings", json={"send_error_reports": True})
    assert client.post("/report-error", json=body).status_code == 204
    [properties] = fresh_reports
    assert properties["$exception_list"][0]["value"] == "x is undefined"
    assert properties["$exception_list"][0]["stacktrace"]["frames"][0]["filename"] == "index-abc.js"
    assert client.post("/report-error", json={**body, "extra": 1}).status_code == 422


def test_a_failed_send_never_raises(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(reports.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    reports._send({})
