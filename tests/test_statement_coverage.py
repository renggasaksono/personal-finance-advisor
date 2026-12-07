"""statement_coverage.py: gaps between statements and statements not uploaded yet.
Synthetic accounts and dates only."""
from datetime import date

import pytest

from statement_coverage import next_period_end, statement_status


def _account(conn, name, type_):
    return conn.execute("INSERT INTO accounts (name, type) VALUES (?, ?)", (name, type_)).lastrowid


def _statements(conn, account_id, source, ends):
    conn.executemany(
        "INSERT INTO statements (file_hash, source_type, account_id, period_start, period_end) "
        "VALUES (?, ?, ?, ?, ?)",
        [(f"{source}-{account_id}-{e}", source, account_id, e[:8] + "01", e) for e in ends])
    conn.commit()


def _by_account(rows):
    return {r["account"]: r for r in rows}


@pytest.mark.parametrize("last, expected", [
    (date(2026, 10, 3), date(2026, 11, 3)),     # card: same day next month
    (date(2026, 1, 31), date(2026, 2, 28)),     # month end stays month end
    (date(2026, 9, 29), date(2026, 10, 31)),    # a short month-end period
    (date(2026, 12, 20), date(2027, 1, 20)),    # year wraps
])
def test_next_period_end(last, expected):
    assert next_period_end(last) == expected


def test_gap_between_statements_is_missing(conn):
    a = _account(conn, "Test Bank", "bank")
    _statements(conn, a, "bank", ["2026-06-30", "2026-07-31", "2026-10-31", "2026-11-30"])
    r = statement_status(conn, date(2026, 12, 2))[0]
    assert r["missing"] == ["2026-08", "2026-09"]
    assert r["status"] == "missing" and not r["due"]
    assert (r["first"], r["last"]) == ("2026-06", "2026-11")


def test_latest_statement_not_uploaded_yet(conn):
    card = _account(conn, "Test Card", "credit")
    _statements(conn, card, "cc", ["2026-09-03", "2026-10-03", "2026-11-03"])
    # The December statement closes on 3 Dec and is due a few days later.
    assert statement_status(conn, date(2026, 12, 5))[0]["status"] == "ok"
    r = statement_status(conn, date(2026, 12, 6))[0]
    assert r["due"] and r["status"] == "due" and r["missing"] == []
    assert r["next_end"] == "2026-12-03"


def test_missing_and_due_both_reported(conn):
    a = _account(conn, "Test Wallet", "ewallet")
    _statements(conn, a, "ewallet", ["2026-07-17", "2026-09-30"])
    r = statement_status(conn, date(2026, 11, 10))[0]
    assert r["missing"] == ["2026-08"] and r["due"] and r["status"] == "missing"


def test_several_statements_in_one_month_count_once(conn):
    a = _account(conn, "Test Operator", "other")
    _statements(conn, a, "travelio-statement", ["2026-09-30"])
    conn.execute("INSERT INTO statements (file_hash, source_type, account_id, period_end) "
                 "VALUES ('unit2', 'travelio-statement', ?, '2026-09-30')", (a,))
    conn.commit()
    rows = statement_status(conn, date(2026, 10, 10))
    assert len(rows) == 1 and rows[0]["status"] == "ok"


def test_owner_statements_get_longer_grace(conn):
    a = _account(conn, "Test Operator", "other")
    _statements(conn, a, "travelio-statement", ["2026-10-31"])
    assert statement_status(conn, date(2026, 12, 14))[0]["status"] == "ok"
    assert statement_status(conn, date(2026, 12, 15))[0]["status"] == "due"


def test_booking_reports_are_not_monthly(conn):
    a = _account(conn, "Test Operator", "other")
    _statements(conn, a, "travelio-booking", ["2025-01-10", "2026-06-10"])
    assert statement_status(conn, date(2026, 12, 1)) == []


def test_accounts_kept_apart_and_sorted(conn):
    b = _account(conn, "Bravo Bank", "bank")
    a = _account(conn, "Alpha Card", "credit")
    _statements(conn, b, "bank", ["2026-10-31", "2026-11-30"])
    _statements(conn, a, "cc", ["2026-09-20", "2026-11-20"])
    rows = statement_status(conn, date(2026, 12, 5))
    assert [r["account"] for r in rows] == ["Alpha Card", "Bravo Bank"]
    got = _by_account(rows)
    assert got["Alpha Card"]["missing"] == ["2026-10"]
    assert got["Bravo Bank"]["status"] == "ok"


def test_no_statements(conn):
    assert statement_status(conn, date(2026, 12, 1)) == []
