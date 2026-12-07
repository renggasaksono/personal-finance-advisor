#!/usr/bin/env python3
"""Local, read-only dashboard for the finance database.

    python scripts/dashboard.py            # opens http://127.0.0.1:8765
    python scripts/dashboard.py --port 9000 --no-open

PRIVACY: the server listens on 127.0.0.1 only (not your network), opens the
database read-only, refuses requests whose Host header is not local (blocks
DNS-rebinding from a web page), and the page loads nothing from the internet.
Stop it with Ctrl+C.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_snapshot as gs  # noqa: E402
import recurring  # noqa: E402
import rental  # noqa: E402
import statement_coverage  # noqa: E402
from init_db import DEFAULT_DB  # noqa: E402

PAGE = Path(__file__).resolve().parent / "dashboard.html"
MAX_ROWS = 2000
# Sortable columns: ?sort=<key>&dir=asc|desc. Whitelisted, never interpolated from input.
SORT_COLUMNS = {
    "date": "t.date", "merchant": "t.merchant COLLATE NOCASE",
    "category": "COALESCE(c.name, '') COLLATE NOCASE", "account": "COALESCE(a.name, '') COLLATE NOCASE",
    "type": "t.type", "amount": "t.amount",
}


def connect_ro(db: Path) -> sqlite3.Connection:
    if not Path(db).exists():
        raise SystemExit(f"Database not found: {db} (run init_db.py first)")
    conn = sqlite3.connect(f"file:{Path(db).resolve()}?mode=ro", uri=True,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


# ---- queries (each returns plain JSON-able data) --------------------------------

def overview(conn: sqlite3.Connection) -> dict:
    months = gs.months_with_data(conn)
    snaps = [gs.build_snapshot(conn, m) for m in months]
    return {"months": snaps}


def meta(conn: sqlite3.Connection, today: date | None = None) -> dict:
    balances = gs.account_balances(conn)
    debt_names = {r[0].strip().lower() for r in conn.execute("SELECT name FROM debts")}
    accounts = []
    for r in conn.execute(
        "SELECT a.id, a.name, a.type, a.starting_balance, COUNT(t.id) AS n, "
        "MIN(t.date) AS first, MAX(t.date) AS last FROM accounts a "
        "LEFT JOIN transactions t ON t.account_id=a.id GROUP BY a.id ORDER BY a.name"):
        accounts.append({**dict(r), "balance": balances.get(r["id"]),
                         "is_debt": r["name"].strip().lower() in debt_names})
    debts = [dict(r) for r in conn.execute(
        "SELECT name, current_balance, monthly_payment, interest_rate, start_date, notes "
        "FROM debts ORDER BY current_balance DESC")]
    goals = [dict(r) for r in conn.execute(
        "SELECT g.name, g.target_amount, g.target_date, g.priority, "
        "COALESCE(SUM(gc.amount), 0) AS saved FROM goals g "
        "LEFT JOIN goal_contributions gc ON gc.goal_id=g.id GROUP BY g.id "
        "ORDER BY CASE g.priority WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 ELSE 2 END, g.name")]
    categories = [r[0] for r in conn.execute("SELECT name FROM categories ORDER BY name")]
    investments = conn.execute(
        "SELECT COALESCE(SUM(v.market_value), 0) FROM investment_valuations v "
        "WHERE v.date = (SELECT MAX(date) FROM investment_valuations w "
        "WHERE w.investment_id = v.investment_id)").fetchone()[0]
    assets = [dict(r) for r in conn.execute(
        "SELECT a.id, a.name, a.type, a.acquired_value, a.acquired_date, "
        "a.current_est_value, a.valuation_date, a.notes, "
        "COALESCE(SUM(d.current_balance), 0) AS linked_debt, "
        "group_concat(d.name, ', ') AS linked_debt_names "
        "FROM assets a LEFT JOIN debts d ON d.linked_asset_id=a.id "
        "GROUP BY a.id ORDER BY a.current_est_value DESC, a.name")]
    return {"accounts": accounts, "debts": debts, "goals": goals, "assets": assets,
            "categories": categories, "investments_total": investments,
            "assets_total": sum(a["current_est_value"] for a in assets),
            "baseline_income": gs.baseline_income(conn),
            "statements": statement_coverage.statement_status(conn, today)}


def properties(conn: sqlite3.Connection) -> dict:
    """Per-property monthly results (rental.py). Local view only."""
    return {"properties": rental.property_report(conn)}


def _int_param(params: dict[str, str], key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(params.get(key, default))))
    except ValueError:
        return default


def _payment(p: recurring.Payment) -> dict:
    return {"due": p.due.isoformat(), "expected": p.expected, "status": p.status,
            "paid": p.paid, "paid_date": p.paid_date.isoformat() if p.paid_date else None,
            "days_late": p.days_late, "minimum": p.minimum, "paid_from": p.paid_from}


def cashflow(conn: sqlite3.Connection, params: dict[str, str],
             today: date | None = None) -> dict:
    """Scheduled payments ahead (recurring.py upcoming) and how recent ones
    went (recurring.py check). ?days= 7..365 ahead (default 30), ?months= 1..12 back."""
    today = today or date.today()
    days = _int_param(params, "days", 30, 7, 365)
    months = _int_param(params, "months", 4, 1, 12)
    out = {"today": today.isoformat(), "days": days, "has_items": False,
           "upcoming": [], "accounts": [], "off_balance": {}, "check": None}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='recurring_items'").fetchone():
        return out
    if not conn.execute("SELECT 1 FROM recurring_items WHERE active = 1").fetchone():
        return out
    out["has_items"] = True
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM accounts")}
    flows, balances, as_of = recurring.forecast(conn, today, days)
    steps, summary = recurring.simulate(flows, balances, as_of, today)
    out["upcoming"] = [{
        "date": st.flow.date.isoformat(), "item": st.flow.item, "kind": st.flow.kind,
        "amount": st.flow.amount, "sign": st.flow.sign, "source": st.flow.source,
        "note": st.flow.note, "item_note": st.flow.item_note,
        "assumed": st.flow.date < today,
        "account": names.get(st.flow.account_id), "balance": st.balance,
        "to_account": names.get(st.flow.to_account_id), "to_balance": st.to_balance,
    } for st in steps]
    out["accounts"] = sorted(({
        "name": names[a], "as_of": s["as_of"].isoformat(), "start": s["start"],
        "in": s["in"], "out": s["out"], "end": s["end"], "lowest": s["lowest"],
        "lowest_date": s["lowest_date"].isoformat(),
    } for a, s in summary.items()), key=lambda r: r["name"])
    out["off_balance"] = recurring.off_balance(flows)
    grid = recurring.check_grid(conn, today, months)
    out["check"] = {
        "months": grid["months"], "unmatched": grid["unmatched"],
        "items": [{"name": r["name"], "kind": r["kind"],
                   "cells": {m: _payment(p) for m, p in r["cells"].items()}}
                  for r in grid["items"]],
        "needs_look": [{"item": n, **_payment(p)} for n, p in grid["needs_look"]],
    }
    return out


def transactions(conn: sqlite3.Connection, params: dict[str, str]) -> dict:
    where, args = [], []
    month = params.get("month", "")
    if ".." in month:                       # "2026-03..2026-11": a range of months
        lo, hi = month.split("..", 1)
        where.append("substr(t.date,1,7) BETWEEN ? AND ?"); args += [lo, hi]
    elif month:
        where.append("substr(t.date,1,7)=?"); args.append(month)
    if params.get("account"):
        where.append("a.name=?"); args.append(params["account"])
    if params.get("type"):
        where.append("t.type=?"); args.append(params["type"])
    cat = params.get("category")
    if cat == "(uncategorized)":
        where.append("t.category_id IS NULL")
    elif cat:
        where.append("c.name=?"); args.append(cat)
    if params.get("q"):
        where.append("(t.merchant LIKE ? OR t.notes LIKE ?)")
        args += [f"%{params['q']}%"] * 2
    sql = ("SELECT t.id, t.date, t.amount, t.type, t.merchant, t.notes, t.source, "
           "COALESCE(c.name, '') AS category, COALESCE(a.name, '') AS account "
           "FROM transactions t LEFT JOIN categories c ON c.id=t.category_id "
           "LEFT JOIN accounts a ON a.id=t.account_id"
           + (" WHERE " + " AND ".join(where) if where else ""))
    col = SORT_COLUMNS.get(params.get("sort", ""), "t.date")
    direction = "ASC" if params.get("dir") == "asc" else "DESC"
    order = f" ORDER BY {col} {direction}, t.date DESC, t.id DESC"
    rows = [dict(r) for r in conn.execute(sql + order, args)]
    totals = {k: sum(r["amount"] for r in rows if r["type"] == k)
              for k in ("income", "expense", "transfer")}
    return {"rows": rows[:MAX_ROWS], "count": len(rows), "truncated": len(rows) > MAX_ROWS,
            "totals": totals}


# ---- server ---------------------------------------------------------------------

def make_handler(conn: sqlite3.Connection, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    lock = threading.Lock()          # one read-only connection, one query at a time
    routes = {
        "/api/overview": lambda q: overview(conn),
        "/api/meta": lambda q: meta(conn),
        "/api/transactions": lambda q: transactions(conn, q),
        "/api/properties": lambda q: properties(conn),
        "/api/cashflow": lambda q: cashflow(conn, q),
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = "pfa-dashboard"

        def log_message(self, *args):          # keep the terminal quiet
            pass

        def _send(self, status, body: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                             "img-src 'self' data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") not in allowed_hosts:
                return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
            handler = routes.get(url.path)
            if not handler:
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                with lock:
                    data = handler(query)
            except sqlite3.Error as exc:
                return self._send(HTTPStatus.INTERNAL_SERVER_ERROR,
                                  json.dumps({"error": str(exc)}).encode(), "application/json")
            self._send(HTTPStatus.OK, json.dumps(data).encode(), "application/json")

    return Handler


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Local read-only finance dashboard.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open a browser tab")
    args = ap.parse_args(argv)
    conn = connect_ro(args.db)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(conn, args.port))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Dashboard: {url}  (local only, read-only; Ctrl+C to stop)")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
