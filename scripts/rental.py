#!/usr/bin/env python3
"""Rental properties run by an operator (Travelio): storage, costs, reports.

How rental money is counted ONCE
--------------------------------
Each owner statement is stored per property and month (property_statements)
and also posted to the operator's ledger account ('Travelio'):
  income   rent before commission (rent_owner + commission)   'Rental Income'
  income   reimbursements (IPL / utilities / internet)        'Rental Income'
  expense  commission + VAT on it                   'Property Management Fee'
  expense  insurance / maintenance / other deductions  'Property Insurance' ...
so income - expense == the statement's net payout. The payout that later lands
in your bank ('BI-FAST CR ... HORIZON INTERNUSA') is then a TRANSFER from the
operator account to the bank, never income again (classify.is_rental_payout).
Account balances follow the money: the operator account is reduced by each
statement's paid amount, and the bank account gains the payout transfer.

Costs you pay yourself (IPL, PBB, utilities, maintenance) stay ordinary bank
or card expenses; link them to a property with `tag` or a `rule`, and they are
subtracted in the per-property view. A mortgage is a debt linked to the asset
(debts.linked_asset_id); its monthly payment is shown as debt service.

Usage:
    python scripts/rental.py list
    python scripts/rental.py report [--property NAME] [--from 2026-01]
    python scripts/rental.py tag 1234 --property "Apartment A" --kind ipl
    python scripts/rental.py untag 1234
    python scripts/rental.py rule add "IPL APARTEMEN A" --property "Apartment A" --kind ipl
    python scripts/rental.py rule list | rule remove ID | rule apply
    python scripts/rental.py reconcile [--dry-run]     # bank payouts -> transfers

Property values (for yield) live on the asset: `setup.py asset set NAME --value 650jt`.
All commands take --db (default: data/finance.db). Local only: no property
names, unit numbers or bookings ever go into a snapshot.
"""
from __future__ import annotations

import argparse
import calendar
import re
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classify import is_rental_payout  # noqa: E402
from ingest_core import commit_transactions, dedup_hash  # noqa: E402
from init_db import DEFAULT_DB, connect  # noqa: E402

MANAGER_ACCOUNTS = {"travelio": "Travelio"}
COST_KINDS = ("ipl", "pbb", "utilities", "maintenance", "insurance", "other")
LINE_KINDS = ("rent", "reimbursement", "insurance", "maintenance", "other_cost")

CAT_PARENT = "Property"
CAT_INCOME = "Rental Income"
CAT_FEE = "Property Management Fee"
CAT_BY_KIND = {"insurance": "Property Insurance",
               "maintenance": "Property Maintenance",
               "other_cost": "Property Other"}
_CATEGORY_TYPES = {CAT_PARENT: "fixed", CAT_INCOME: "irregular", CAT_FEE: "variable",
                   "Property Insurance": "fixed", "Property Maintenance": "irregular",
                   "Property Other": "irregular"}


class RentalError(SystemExit):
    """User-facing error: message printed, exit status 1."""


# --------------------------------------------------------------------------
# Properties, accounts, categories
# --------------------------------------------------------------------------

def listing_key(title: str) -> str:
    """Normalize an operator listing title so the wrapped / unwrapped forms on
    different reports match ('... Apartment By' + 'Travelio' on the next line)."""
    s = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    s = re.sub(r"(?:\s+(?:by\s+)?travelio|\s+by)+$", "", " " + s)
    return s.strip()


def display_name(title: str) -> str:
    """The listing title without the operator suffix: the asset's name."""
    s = re.sub(r"\s+", " ", title).strip()
    return re.sub(r"(?:\s+(?:By\s+)?Travelio|\s+By)+$", "", " " + s, flags=re.I).strip()


def ensure_manager_account(conn: sqlite3.Connection, manager: str = "travelio") -> int:
    name = MANAGER_ACCOUNTS.get(manager, manager.title())
    row = conn.execute("SELECT id FROM accounts WHERE name=? COLLATE NOCASE", (name,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO accounts (name, type, starting_balance) VALUES (?, 'other', 0)",
                        (name,)).lastrowid


def ensure_categories(conn: sqlite3.Connection) -> dict[str, int]:
    ids: dict[str, int] = {}
    for name, typ in _CATEGORY_TYPES.items():
        row = conn.execute("SELECT id FROM categories WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if row:
            ids[name] = row[0]
        else:
            parent = ids.get(CAT_PARENT) if name != CAT_PARENT else None
            ids[name] = conn.execute(
                "INSERT INTO categories (name, type, parent_id) VALUES (?,?,?)",
                (name, typ, parent)).lastrowid
    return ids


def get_or_create_property(conn: sqlite3.Connection, title: str,
                           manager: str = "travelio") -> tuple[int, bool]:
    """(property_id, created). A new property gets an asset (value 0 until you
    set it) named after the listing, and the operator's ledger account."""
    key = listing_key(title)
    if not key:
        raise RentalError("Empty property name on the statement.")
    row = conn.execute("SELECT id FROM properties WHERE listing_key=?", (key,)).fetchone()
    if row:
        return row[0], False
    account_id = ensure_manager_account(conn, manager)
    asset_id = conn.execute(
        "INSERT INTO assets (name, type, current_est_value, notes) VALUES (?, 'property', 0, ?)",
        (display_name(title), f"Managed by {MANAGER_ACCOUNTS.get(manager, manager)}")).lastrowid
    pid = conn.execute(
        "INSERT INTO properties (asset_id, manager, listing_key, account_id) VALUES (?,?,?,?)",
        (asset_id, manager, key, account_id)).lastrowid
    return pid, True


def find_property(conn: sqlite3.Connection, ref: str) -> tuple[int, str]:
    """Property by id, exact asset name, or a unique case-insensitive substring."""
    rows = conn.execute("SELECT p.id, a.name FROM properties p JOIN assets a ON a.id=p.asset_id").fetchall()
    if ref.isdigit():
        hit = [r for r in rows if r[0] == int(ref)]
    else:
        hit = [r for r in rows if r[1].lower() == ref.lower()] or \
              [r for r in rows if ref.lower() in r[1].lower()]
    if len(hit) == 1:
        return hit[0]
    names = ", ".join(f"{i}: {n}" for i, n in rows) or "none yet (import a statement first)"
    what = "matches several properties" if hit else "matches no property"
    raise RentalError(f"{ref!r} {what}. Properties: {names}")


def rental_account_ids(conn: sqlite3.Connection) -> set[int]:
    """Operator ledger accounts (their income is rental income)."""
    try:
        return {r[0] for r in conn.execute(
            "SELECT DISTINCT account_id FROM properties WHERE account_id IS NOT NULL")}
    except sqlite3.OperationalError:        # DB from before the rental tables
        return set()


def payouts_paid(conn: sqlite3.Connection, month: str = "9999-12") -> dict[int, int]:
    """Total paid out of each operator account up to month end (for balances)."""
    try:
        rows = conn.execute(
            "SELECT p.account_id, SUM(s.paid_amount) FROM property_statements s "
            "JOIN properties p ON p.id=s.property_id "
            "WHERE s.paid_date IS NOT NULL AND substr(s.paid_date,1,7) <= ? "
            "AND p.account_id IS NOT NULL GROUP BY p.account_id", (month,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {aid: int(total or 0) for aid, total in rows}


# --------------------------------------------------------------------------
# Storing a parsed statement / booking report
# --------------------------------------------------------------------------

def month_end(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{month}-{calendar.monthrange(y, m)[1]:02d}"


def _ref_prefix(property_id: int, month: str) -> str:
    return f"rental:{property_id}:{month}:"


def store_statement(conn: sqlite3.Connection, property_id: int, st: dict,
                    file_hash: str | None = None) -> str:
    """Insert or replace the property's statement for st['month'], and its
    ledger rows. Returns 'inserted', 'replaced' or 'kept' (an already-paid
    version is not replaced by an unpaid download of the same month)."""
    month = st["month"]
    old = conn.execute("SELECT id, paid_date FROM property_statements "
                       "WHERE property_id=? AND month=?", (property_id, month)).fetchone()
    if old and old[1] and not st.get("paid_date"):
        return "kept"
    if old:
        conn.execute("DELETE FROM property_statements WHERE id=?", (old[0],))
        conn.execute("DELETE FROM transactions WHERE external_ref LIKE ?",
                     (_ref_prefix(property_id, month) + "%",))
    sid = conn.execute(
        "INSERT INTO property_statements (property_id, month, rent_owner, commission, fee_vat, "
        "reimbursements, deductions, deductions_vat, net_payout, paid_date, paid_amount, file_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (property_id, month, st["rent_owner"], st["commission"], st["fee_vat"],
         st["reimbursements"], st["deductions"], st["deductions_vat"], st["net_payout"],
         st.get("paid_date"), st.get("paid_amount"), file_hash)).lastrowid
    conn.executemany(
        "INSERT INTO property_statement_lines (statement_id, kind, amount, commission, vat, booking_ref) "
        "VALUES (?,?,?,?,?,?)",
        [(sid, ln["kind"], ln["amount"], ln["commission"], ln["vat"], ln.get("booking_ref"))
         for ln in st["lines"]])
    _post_ledger(conn, property_id, st)
    return "replaced" if old else "inserted"


def _post_ledger(conn: sqlite3.Connection, property_id: int, st: dict) -> None:
    cats = ensure_categories(conn)
    account_id, name = conn.execute(
        "SELECT p.account_id, a.name FROM properties p JOIN assets a ON a.id=p.asset_id "
        "WHERE p.id=?", (property_id,)).fetchone()
    month, day = st["month"], month_end(st["month"])
    by_kind: dict[str, int] = {}
    for ln in st["lines"]:
        if ln["kind"] in CAT_BY_KIND:          # deductions: owner amount + their VAT
            by_kind[ln["kind"]] = by_kind.get(ln["kind"], 0) - ln["amount"] - ln["vat"]
    entries = [   # (key, signed amount: + income / - expense, category, label)
        ("rent", st["rent_owner"] + st["commission"], CAT_INCOME, "rent"),
        ("reimbursement", st["reimbursements"], CAT_INCOME, "reimbursement"),
        ("fee", -(st["commission"] + st["fee_vat"]), CAT_FEE, "commission + VAT"),
    ] + [(k, -v, CAT_BY_KIND[k], k.replace("_", " ")) for k, v in sorted(by_kind.items())]
    rows = []
    for key, signed, cat, label in entries:
        if not signed:
            continue
        rows.append((day, abs(signed), "income" if signed > 0 else "expense", cats[cat],
                     f"Travelio {label} · {name}", account_id, None, "statement",
                     f"Owner statement {month}", _ref_prefix(property_id, month) + key))
    commit_transactions(conn, rows)


def store_bookings(conn: sqlite3.Connection, property_id: int, bookings: list[dict]) -> int:
    """Upsert bookings by booking_ref. Returns rows written."""
    n = 0
    for b in bookings:
        conn.execute(
            "INSERT INTO property_bookings (property_id, booking_ref, booked_date, check_in, "
            "check_out, no_show, amount) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(booking_ref) DO UPDATE SET property_id=excluded.property_id, "
            "booked_date=excluded.booked_date, check_in=excluded.check_in, "
            "check_out=excluded.check_out, no_show=excluded.no_show, amount=excluded.amount",
            (property_id, b["booking_ref"], b.get("booked_date"), b["check_in"],
             b["check_out"], int(bool(b.get("no_show"))), b["amount"]))
        n += 1
    return n


# --------------------------------------------------------------------------
# Payouts in the bank -> transfers
# --------------------------------------------------------------------------

def reconcile_payouts(conn: sqlite3.Connection, days: int = 7, dry_run: bool = False) -> list[dict]:
    """Re-type operator payouts recorded as bank income into transfers (the
    income is already counted from the statements). Only when an operator
    account exists. Each result says whether a statement's paid amount matches."""
    rental = rental_account_ids(conn)
    if not rental:
        return []
    paid = conn.execute("SELECT paid_date, paid_amount FROM property_statements "
                        "WHERE paid_date IS NOT NULL").fetchall()
    out = []
    for tid, d, amount, merchant, acct, ext in conn.execute(
            "SELECT id, date, amount, merchant, account_id, external_ref FROM transactions "
            "WHERE type='income'").fetchall():
        if acct in rental or not is_rental_payout(merchant or ""):
            continue
        day = date.fromisoformat(d)
        matched = any(int(pa) == int(amount) and abs(date.fromisoformat(pd) - day) <= timedelta(days=days)
                      for pd, pa in paid)
        out.append({"id": tid, "date": d, "amount": int(amount), "matched": matched})
        if dry_run:
            continue
        conn.execute("UPDATE transactions SET type='transfer' WHERE id=?", (tid,))
        if not ext:   # keep re-imports of the bank statement deduplicating
            h = dedup_hash(d, amount, "transfer", merchant, acct, None, 0)
            try:
                conn.execute("UPDATE transactions SET dedup_hash=? WHERE id=?", (h, tid))
            except sqlite3.IntegrityError:
                pass
    return out


# --------------------------------------------------------------------------
# Own costs: tags and rules
# --------------------------------------------------------------------------

def tag(conn, transaction_id: int, property_id: int, kind: str) -> None:
    if kind not in COST_KINDS:
        raise RentalError(f"--kind must be one of {', '.join(COST_KINDS)}")
    if not conn.execute("SELECT 1 FROM transactions WHERE id=?", (transaction_id,)).fetchone():
        raise RentalError(f"No transaction with id {transaction_id}.")
    conn.execute("INSERT INTO property_cost_links (transaction_id, property_id, kind) VALUES (?,?,?) "
                 "ON CONFLICT(transaction_id) DO UPDATE SET property_id=excluded.property_id, "
                 "kind=excluded.kind", (transaction_id, property_id, kind))


def apply_rules(conn: sqlite3.Connection) -> int:
    """Link untagged expense rows whose description contains a rule's pattern.
    Rows on an operator account are never linked (they are statement figures)."""
    rental = rental_account_ids(conn)
    n = 0
    rules = conn.execute("SELECT pattern, property_id, kind FROM property_cost_rules ORDER BY id").fetchall()
    for tid, merchant, acct in conn.execute(
            "SELECT t.id, t.merchant, t.account_id FROM transactions t "
            "LEFT JOIN property_cost_links l ON l.transaction_id=t.id "
            "WHERE l.transaction_id IS NULL AND t.type='expense'").fetchall():
        if acct in rental:
            continue
        low = (merchant or "").lower()
        for pattern, pid, kind in rules:
            if pattern.lower() in low:
                conn.execute("INSERT INTO property_cost_links VALUES (?,?,?)", (tid, pid, kind))
                n += 1
                break
    return n


# --------------------------------------------------------------------------
# Per-property monthly view
# --------------------------------------------------------------------------

def _months(first: str, last: str) -> list[str]:
    out, y, m = [], int(first[:4]), int(first[5:7])
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def nights_by_month(conn: sqlite3.Connection, property_id: int) -> dict[str, dict]:
    """Booked nights per month (stays split across months), and how many of them
    were no-shows (paid, not occupied)."""
    out: dict[str, dict] = {}
    for ci, co, ns in conn.execute("SELECT check_in, check_out, no_show FROM property_bookings "
                                   "WHERE property_id=?", (property_id,)):
        d, end = date.fromisoformat(ci), date.fromisoformat(co)
        while d < end:
            rec = out.setdefault(d.strftime("%Y-%m"), {"nights": 0, "no_show_nights": 0})
            rec["nights"] += 1
            rec["no_show_nights"] += ns
            d += timedelta(days=1)
    return out


def property_report(conn: sqlite3.Connection, since: str | None = None) -> list[dict]:
    """Per property: monthly rows and a trailing-12-month summary with yield."""
    result = []
    for pid, aid, name, value, acquired in conn.execute(
            "SELECT p.id, a.id, a.name, a.current_est_value, a.acquired_value FROM properties p "
            "JOIN assets a ON a.id=p.asset_id ORDER BY a.name").fetchall():
        stmts = {r[0]: r for r in conn.execute(
            "SELECT month, rent_owner, commission, fee_vat, reimbursements, deductions, "
            "deductions_vat, net_payout, paid_date FROM property_statements WHERE property_id=?",
            (pid,))}
        own: dict[str, dict[str, int]] = {}
        for m, kind, typ, amount in conn.execute(
                "SELECT substr(t.date,1,7), l.kind, t.type, t.amount FROM property_cost_links l "
                "JOIN transactions t ON t.id=l.transaction_id WHERE l.property_id=?", (pid,)):
            sign = -1 if typ == "income" else (0 if typ == "transfer" else 1)
            own.setdefault(m, {})[kind] = own.get(m, {}).get(kind, 0) + sign * int(amount)
        nights = nights_by_month(conn, pid)
        mortgage = conn.execute("SELECT COALESCE(SUM(monthly_payment),0) FROM debts "
                                "WHERE linked_asset_id=?", (aid,)).fetchone()[0]
        known = sorted(set(stmts) | set(own))
        if not known:
            result.append({"id": pid, "name": name, "value": value, "acquired_value": acquired,
                           "months": [], "ttm": None, "mortgage_monthly": mortgage})
            continue
        months = []
        for m in _months(known[0], known[-1]):
            if since and m < since:
                continue
            s = stmts.get(m)
            costs = own.get(m, {})
            own_total = sum(costs.values())
            # Nights are known only where a booking report covers the month.
            n = nights.get(m, {"nights": None, "no_show_nights": None})
            days = calendar.monthrange(int(m[:4]), int(m[5:7]))[1]
            row = {"month": m, "has_statement": bool(s), "own_costs": own_total,
                   "own_costs_by_kind": costs, "nights": n["nights"],
                   "no_show_nights": n["no_show_nights"],
                   "occupancy": round(n["nights"] / days, 4) if n["nights"] else None,
                   "mortgage": mortgage}
            if s:
                _, ro, com, fv, reimb, ded, dvat, net, paid = s
                row.update({"rent_gross": ro + com, "commission": com, "fee_vat": fv,
                            "reimbursements": reimb, "deductions": ded + dvat,
                            "net_payout": net, "paid_date": paid,
                            "adr": round((ro + com) / n["nights"]) if n["nights"] else None})
            row["net_income"] = (row.get("net_payout") or 0) - own_total
            row["cash_flow"] = row["net_income"] - mortgage
            months.append(row)
        last = known[-1]
        y, mo = int(last[:4]), int(last[5:7])
        start = f"{y - 1:04d}-{mo:02d}" if mo == 12 else f"{y - 1:04d}-{mo + 1:02d}"
        window = [r for r in months if start <= r["month"] <= last]
        ttm_net = sum(r["net_income"] for r in window)
        stmt_months = sum(1 for r in window if r["has_statement"])
        ttm = {"from": start, "to": last, "months_with_statement": stmt_months,
               "rent_gross": sum(r.get("rent_gross") or 0 for r in window),
               "net_income": ttm_net,
               "net_yield": round(ttm_net / value, 4) if value else None,
               "net_yield_on_cost": round(ttm_net / acquired, 4) if acquired else None}
        result.append({"id": pid, "name": name, "value": value, "acquired_value": acquired,
                       "months": months, "ttm": ttm, "mortgage_monthly": mortgage})
    return result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _fmt(n) -> str:
    return "-" if n is None else f"{int(n):,}"


def _cmd_list(conn, a) -> None:
    rows = conn.execute(
        "SELECT p.id, a.name, a.current_est_value, COUNT(s.id), MIN(s.month), MAX(s.month) "
        "FROM properties p JOIN assets a ON a.id=p.asset_id "
        "LEFT JOIN property_statements s ON s.property_id=p.id GROUP BY p.id ORDER BY a.name").fetchall()
    if not rows:
        print("No properties yet. Import Travelio statements with ingest_travelio.py.")
    for pid, name, value, n, first, last in rows:
        print(f"{pid}: {name}  value {_fmt(value)}  statements {n}"
              + (f" ({first} – {last})" if n else ""))


def _cmd_report(conn, a) -> None:
    props = property_report(conn, a.since)
    if a.property:
        pid, _ = find_property(conn, a.property)
        props = [p for p in props if p["id"] == pid]
    for p in props:
        print(f"\n== {p['name']} (value {_fmt(p['value'])}) ==")
        print(f"{'month':8} {'rent':>12} {'fee+VAT':>11} {'deduct':>10} {'reimb':>10} "
              f"{'payout':>12} {'own costs':>10} {'net':>12} {'nights':>6} {'occ':>5}")
        for r in p["months"]:
            if not r["has_statement"] and not r["own_costs"]:
                print(f"{r['month']:8} {'(no statement)':>12}")
                continue
            fee = (r.get("commission") or 0) + (r.get("fee_vat") or 0)
            occ = "-" if r["occupancy"] is None else f"{r['occupancy']:.0%}"
            print(f"{r['month']:8} {_fmt(r.get('rent_gross')):>12} {_fmt(fee):>11} "
                  f"{_fmt(r.get('deductions')):>10} {_fmt(r.get('reimbursements')):>10} "
                  f"{_fmt(r.get('net_payout')):>12} {_fmt(r['own_costs']):>10} "
                  f"{_fmt(r['net_income']):>12} {_fmt(r['nights']):>6} {occ:>5}")
        stale = [r["month"] for r in p["months"] if r["has_statement"] and not r.get("paid_date")
                 and (r.get("net_payout") or 0) > 0 and r["month"] < p["months"][-1]["month"]]
        if stale:
            print(f"No 'Paid' line on: {', '.join(stale)} (re-download after payment; "
                  "until then the payout counts as still owed by Travelio)")
        t = p["ttm"]
        if t:
            y = "-" if t["net_yield"] is None else f"{t['net_yield']:.2%}"
            print(f"12 months to {t['to']}: net {_fmt(t['net_income'])} "
                  f"({t['months_with_statement']} month(s) with a statement), net yield {y}"
                  + ("" if p["value"] else "  [set a value: setup.py asset set NAME --value ...]"))


def _cmd_tag(conn, a) -> None:
    pid, name = find_property(conn, a.property)
    for tid in a.ids:
        tag(conn, tid, pid, a.kind)
    print(f"Linked {len(a.ids)} transaction(s) to {name!r} as {a.kind}.")


def _cmd_untag(conn, a) -> None:
    n = sum(conn.execute("DELETE FROM property_cost_links WHERE transaction_id=?", (t,)).rowcount
            for t in a.ids)
    print(f"Unlinked {n} transaction(s).")


def _cmd_rule_add(conn, a) -> None:
    if a.kind not in COST_KINDS:
        raise RentalError(f"--kind must be one of {', '.join(COST_KINDS)}")
    pid, name = find_property(conn, a.property)
    conn.execute("INSERT OR REPLACE INTO property_cost_rules (pattern, property_id, kind) VALUES (?,?,?)",
                 (a.pattern, pid, a.kind))
    print(f"Rule added: descriptions containing {a.pattern!r} -> {name!r} ({a.kind}).")
    print(f"Linked {apply_rules(conn)} existing transaction(s).")


def _cmd_rule_list(conn, a) -> None:
    rows = conn.execute("SELECT r.id, r.pattern, a.name, r.kind FROM property_cost_rules r "
                        "JOIN properties p ON p.id=r.property_id JOIN assets a ON a.id=p.asset_id "
                        "ORDER BY r.id").fetchall()
    for rid, pattern, name, kind in rows:
        print(f"{rid}: {pattern!r} -> {name} ({kind})")
    if not rows:
        print("No rules.")


def _cmd_rule_remove(conn, a) -> None:
    n = conn.execute("DELETE FROM property_cost_rules WHERE id=?", (a.id,)).rowcount
    print("Removed." if n else f"No rule {a.id}.")


def _cmd_rule_apply(conn, a) -> None:
    print(f"Linked {apply_rules(conn)} transaction(s).")


def _cmd_reconcile(conn, a) -> None:
    res = reconcile_payouts(conn, a.days, a.dry_run)
    verb = "would re-type" if a.dry_run else "re-typed"
    print(f"{verb} {len(res)} payout(s) from income to transfer.")
    for r in res:
        if not r["matched"]:
            print(f"  id {r['id']} on {r['date']}: no statement's paid amount matches; "
                  "import that month's statement or its income is missing.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Rental properties managed by Travelio.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List properties").set_defaults(fn=_cmd_list)
    c = sub.add_parser("report", help="Per-property monthly results")
    c.add_argument("--property")
    c.add_argument("--from", dest="since", help="YYYY-MM")
    c.set_defaults(fn=_cmd_report)
    c = sub.add_parser("tag", help="Link bank/card transactions to a property as its cost")
    c.add_argument("ids", nargs="+", type=int)
    c.add_argument("--property", required=True)
    c.add_argument("--kind", required=True, choices=COST_KINDS)
    c.set_defaults(fn=_cmd_tag)
    c = sub.add_parser("untag", help="Remove links")
    c.add_argument("ids", nargs="+", type=int)
    c.set_defaults(fn=_cmd_untag)
    rule = sub.add_parser("rule", help="Description -> property rules").add_subparsers(
        dest="action", required=True)
    c = rule.add_parser("add")
    c.add_argument("pattern")
    c.add_argument("--property", required=True)
    c.add_argument("--kind", required=True, choices=COST_KINDS)
    c.set_defaults(fn=_cmd_rule_add)
    rule.add_parser("list").set_defaults(fn=_cmd_rule_list)
    c = rule.add_parser("remove")
    c.add_argument("id", type=int)
    c.set_defaults(fn=_cmd_rule_remove)
    rule.add_parser("apply").set_defaults(fn=_cmd_rule_apply)
    c = sub.add_parser("reconcile", help="Re-type Travelio payouts in your bank as transfers")
    c.add_argument("--days", type=int, default=7)
    c.add_argument("--dry-run", action="store_true")
    c.set_defaults(fn=_cmd_reconcile)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if not args.db.exists():
        raise RentalError(f"DB not found: {args.db}. Run init_db.py first.")
    conn = connect(args.db)
    try:
        args.fn(conn, args)
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
