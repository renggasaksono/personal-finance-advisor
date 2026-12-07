"""dashboard.py: local read-only server. Seed data only."""
import http.client
import json
import socket
import sqlite3
import threading
from http.server import ThreadingHTTPServer

import pytest

import dashboard
from ingest_core import commit_transactions


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(seeded_db_path, seeded_conn):
    commit_transactions(seeded_conn, [
        ("2026-08-25", 25_000_000, "income", None, "<b>Gaji</b> PT Contoh", 1, None, "sheet", None),
        ("2026-09-03", 75_000, "expense", None, "Warung Sate", 1, None, "sheet", None),
    ])
    seeded_conn.commit()
    port = _free_port()
    conn = dashboard.connect_ro(seeded_db_path)
    srv = ThreadingHTTPServer(("127.0.0.1", port), dashboard.make_handler(conn, port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port, conn
    srv.shutdown()
    srv.server_close()


def _get(port, path, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    r = c.getresponse()
    body = r.read()
    return r.status, dict(r.getheaders()), body


def test_page_served_with_strict_headers(server):
    port, _ = server
    status, headers, body = _get(port, "/")
    assert status == 200 and b"Family Finances" in body
    assert "connect-src 'self'" in headers["Content-Security-Policy"]
    assert headers["Cache-Control"] == "no-store"


def test_page_loads_nothing_from_the_internet():
    html = dashboard.PAGE.read_text(encoding="utf-8")
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html


def test_foreign_host_refused(server):
    """A web page that rebinds its own domain to 127.0.0.1 can't read the data."""
    port, _ = server
    assert _get(port, "/api/meta", host="evil.example:80")[0] == 403
    assert _get(port, "/api/meta", host=f"localhost:{port}")[0] == 200


def test_overview_matches_snapshot_logic(server):
    port, conn = server
    data = json.loads(_get(port, "/api/overview")[2])
    months = [m["month"] for m in data["months"]]
    assert months == ["2026-08", "2026-09"]
    aug = data["months"][0]
    assert aug["total_income"] == 25_000_000 and aug["income_basis"] == "actual"
    assert aug["category_totals"]                         # seed spending


def test_transactions_filters_and_totals(server):
    port, _ = server
    d = json.loads(_get(port, "/api/transactions?month=2026-09")[2])
    assert d["count"] == 1 and d["rows"][0]["merchant"] == "Warung Sate"
    d = json.loads(_get(port, "/api/transactions?type=income")[2])
    assert d["totals"]["income"] == 25_000_000 and d["totals"]["expense"] == 0
    d = json.loads(_get(port, "/api/transactions?category=(uncategorized)&type=expense")[2])
    assert all(r["category"] == "" for r in d["rows"]) and d["count"] >= 1
    d = json.loads(_get(port, "/api/transactions?q=sate")[2])
    assert d["count"] == 1
    # Raw text comes back as data; the page escapes it when rendering.
    d = json.loads(_get(port, "/api/transactions?q=Gaji")[2])
    assert d["rows"][0]["merchant"] == "<b>Gaji</b> PT Contoh"


def test_meta_accounts_balances(server):
    port, conn = server
    m = json.loads(_get(port, "/api/meta")[2])
    n_accounts = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    assert len(m["accounts"]) == n_accounts > 0
    acct1 = next(a for a in m["accounts"] if a["id"] == 1)
    assert acct1["balance"] == dashboard.gs.account_balances(conn)[1]
    assert m["baseline_income"] == 25_000_000
    assert m["statements"] == []        # the seed has no statements


def test_database_is_opened_read_only(server):
    _, conn = server
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM transactions")


def test_unknown_path_404(server):
    port, _ = server
    assert _get(port, "/api/nope")[0] == 404


def test_meta_lists_assets_with_linked_debt(seeded_db_path, seeded_conn):
    seeded_conn.execute(
        "INSERT INTO assets (id, name, type, acquired_value, current_est_value) "
        "VALUES (901, 'Apartemen Contoh', 'property', 400000000, 600000000), "
        "(902, 'Motor Contoh', 'vehicle', NULL, 0)")
    seeded_conn.execute(
        "INSERT INTO debts (name, current_balance, linked_asset_id) "
        "VALUES ('KPR Contoh', 250000000, 901)")
    seeded_conn.commit()
    conn = dashboard.connect_ro(seeded_db_path)
    m = dashboard.meta(conn)
    by_name = {a["name"]: a for a in m["assets"]}
    apt = by_name["Apartemen Contoh"]
    assert apt["linked_debt"] == 250_000_000 and apt["linked_debt_names"] == "KPR Contoh"
    assert by_name["Motor Contoh"]["linked_debt"] == 0
    assert m["assets_total"] == sum(a["current_est_value"] for a in m["assets"])
    assert m["assets"][0]["current_est_value"] >= m["assets"][-1]["current_est_value"]


def test_transactions_sort(server):
    port, _ = server
    d = json.loads(_get(port, "/api/transactions?sort=amount&dir=asc")[2])
    amounts = [r["amount"] for r in d["rows"]]
    assert amounts == sorted(amounts)
    d = json.loads(_get(port, "/api/transactions?sort=merchant&dir=desc")[2])
    names = [(r["merchant"] or "").lower() for r in d["rows"]]
    assert names == sorted(names, reverse=True)
    # Unknown keys fall back to newest first instead of reaching the SQL.
    d = json.loads(_get(port, "/api/transactions?sort=t.id;DROP&dir=x")[2])
    dates = [r["date"] for r in d["rows"]]
    assert dates == sorted(dates, reverse=True)


def test_transactions_month_range(server):
    port, _ = server
    d = json.loads(_get(port, "/api/transactions?month=2026-08..2026-09")[2])
    months = {r["date"][:7] for r in d["rows"]}
    assert months <= {"2026-08", "2026-09"} and {"2026-08", "2026-09"} <= months
    d = json.loads(_get(port, "/api/transactions?month=2026-09..2026-09")[2])
    assert d["count"] == 1


def test_cashflow_without_recurring_items(server):
    port, _ = server
    status, _, body = _get(port, "/api/cashflow?days=abc")
    data = json.loads(body)
    assert status == 200 and data["has_items"] is False and data["days"] == 30
    assert data["upcoming"] == [] and data["check"] is None


def test_cashflow_forecast_and_history(conn, db_path):
    from datetime import date

    from test_recurring import _sched, _setup, _txn
    _setup(conn)
    conn.execute("UPDATE accounts SET starting_balance = 500000 WHERE id = 3")
    _txn(conn, "2026-12-03", 3_500_000, "OPENING", ttype="income")  # 2M after Power
    _txn(conn, "2026-12-03", 1, "X", account=3, ttype="income")
    _txn(conn, "2026-11-13", 1_500_000, "PLN POWER NOV")          # 3 days late
    _sched(conn, "Salary", kind="income", amount=5_000_000, due_day=15,
           notes="Forecast: typical amount")
    _sched(conn, "Power", amount=1_500_000, due_day=10, match_pattern="pln power")
    _sched(conn, "Top up B", kind="transfer", amount=1_000_000, due_day=12, to_account_id=3)
    _sched(conn, "Streaming", kind="subscription", account_id=2, amount=65_000, due_day=11)
    ro = dashboard.connect_ro(db_path)
    data = dashboard.cashflow(ro, {"days": "20", "months": "1"}, today=date(2026, 12, 6))
    assert ro.row_factory is sqlite3.Row          # the shared connection is left alone
    json.dumps(data)
    assert data["has_items"] and data["days"] == 20
    rows = {r["item"]: r for r in data["upcoming"]}
    # Bank A: 2M - 1.5M (10th) - 1M (12th) = -0.5M, then + 5M salary.
    assert rows["Power"]["balance"] == 500_000 and rows["Power"]["account"] == "Bank A"
    assert rows["Top up B"]["balance"] == -500_000
    assert rows["Top up B"]["to_account"] == "Bank B" and rows["Top up B"]["to_balance"] == 1_500_001
    assert rows["Salary"]["sign"] == 1 and rows["Salary"]["balance"] == 4_500_000
    assert rows["Salary"]["item_note"] == "Forecast: typical amount"
    assert rows["Power"]["item_note"] == ""
    assert rows["Streaming"]["account"] is None and rows["Streaming"]["balance"] is None
    accts = {a["name"]: a for a in data["accounts"]}
    assert accts["Bank A"]["lowest"] == -500_000 and accts["Bank A"]["lowest_date"] == "2026-12-12"
    assert accts["Bank B"]["lowest"] == 500_001 and accts["Bank B"]["end"] == 1_500_001
    assert data["off_balance"] == {"on the card; paid with its bill": 65_000}
    check = data["check"]
    assert check["months"] == ["2026-11", "2026-12"]
    power = next(r for r in check["items"] if r["name"] == "Power")
    assert power["cells"]["2026-11"]["status"] == "ok"            # within the 3-day grace
    assert power["cells"]["2026-11"]["paid_date"] == "2026-11-13"
    assert "2026-12" not in power["cells"]                       # due after today
    assert "Salary" in check["unmatched"]


def test_cashflow_days_clamped(conn, db_path):
    from datetime import date

    from test_recurring import _sched, _setup
    _setup(conn)
    _sched(conn, "Power")
    data = dashboard.cashflow(dashboard.connect_ro(db_path), {"days": "9999", "months": "0"},
                              today=date(2026, 12, 6))
    assert data["days"] == 365 and len(data["check"]["months"]) == 2
