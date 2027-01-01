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


def test_upcoming_without_recurring_items(server):
    port, _ = server
    status, _, body = _get(port, "/api/upcoming?days=abc")
    data = json.loads(body)
    assert status == 200 and data["has_items"] is False and data["days"] == 30
    assert data["rows"] == [] and data["stopped"] == []


def test_upcoming_list_and_totals(conn, db_path):
    from datetime import date

    from test_recurring import _sched, _setup
    _setup(conn)
    _sched(conn, "Salary", kind="income", amount=5_000_000, due_day=15)
    _sched(conn, "Side job", kind="income", amount=900_000, due_day=20, stopped_from="2026-12-01")
    _sched(conn, "Power", amount=1_500_000, due_day=6)
    _sched(conn, "Top up B", kind="transfer", amount=1_000_000, due_day=12, to_account_id=3)
    _sched(conn, "Streaming", kind="subscription", account_id=2, amount=65_000, due_day=11)
    gym = _sched(conn, "Gym", amount=400_000, due_day=14)
    conn.execute("INSERT INTO recurring_skips VALUES (?, '2026-12-14')", (gym["id"],))
    conn.commit()
    ro = dashboard.connect_ro(db_path)
    data = dashboard.upcoming(ro, {"days": "20"}, today=date(2026, 12, 6))
    assert ro.row_factory is sqlite3.Row          # the shared connection is left alone
    json.dumps(data)
    assert [(r["date"][8:], r["item"], r["flow"]) for r in data["rows"]] == [
        ("06", "Power", "out"), ("11", "Streaming", "card"), ("12", "Top up B", "move"),
        ("15", "Salary", "in")]
    assert data["rows"][2]["to_account"] == "Bank B"
    # Card charges and own-account moves aren't counted.
    assert data["total_in"] == 5_000_000 and data["total_out"] == 1_500_000
    assert data["stopped"] == [{"item": "Side job", "from": "2026-12-01"}]
    assert data["skipped"] == [{"item": "Gym", "date": "2026-12-14"}]


def test_upcoming_works_before_migration(conn, db_path):
    """A DB without the stop/skip columns still lists its schedule."""
    from datetime import date

    from test_recurring import _before_stop_and_skip, _sched, _setup
    _setup(conn)
    _sched(conn, "Power")
    _before_stop_and_skip(conn)
    data = dashboard.upcoming(dashboard.connect_ro(db_path), {"days": "9999"},
                              today=date(2026, 12, 6))
    assert data["days"] == 365 and len(data["rows"]) == 12
