#!/usr/bin/env python3
"""Generate monthly snapshots — the ONLY data ever sent to Claude.

Rolls up the local ledger into the `snapshots` table: income, expense, savings
rate, per-category totals, budget status, goal progress, net worth, and DTI.
Everything is computed deterministically in Python/SQL. No AI here.

PRIVACY: snapshots contain aggregates and goal targets only — no per-
transaction detail, no merchant names, no family-member identities. Raw
transactions / family_profile / investments / assets / debts never leave the
machine. Use --show to see exactly what a snapshot contains before sharing.

Usage:
    python scripts/generate_snapshot.py 2026-08          # one month
    python scripts/generate_snapshot.py --all            # every month with data
    python scripts/generate_snapshot.py 2026-08 --show   # print the snapshot JSON
    python scripts/generate_snapshot.py 2026-08 --show --dry-run   # don't write
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classify import (bank_direction, is_card_payment, is_deposit,  # noqa: E402
                      is_owner_transfer, is_rental_payout, is_wallet_topup,
                      load_context, untracked_transfer_sign)
from init_db import DEFAULT_DB, connect  # noqa: E402
from rental import payouts_paid, rental_account_ids  # noqa: E402


def liability_account_ids(conn: sqlite3.Connection) -> set[int]:
    """Accounts that hold money owed rather than money held: type 'credit',
    or any account whose name matches a debts row (older setups)."""
    debt_names = {r[0].strip().lower() for r in conn.execute("SELECT name FROM debts")}
    return {aid for aid, name, typ in
            conn.execute("SELECT id, name, type FROM accounts")
            if typ == "credit" or name.strip().lower() in debt_names}


# E-wallet money-in that gives back spending rather than earning anything.
_WALLET_CREDIT_RE = re.compile(r"\b(?:cashback|refund|reversal|pengembalian)\b", re.I)


def spending_credit_rows(conn: sqlite3.Connection) -> list[tuple]:
    """(id, account_id, date, amount, own category) of income rows that give
    spending back rather than being household income: every credit on a
    liability account (refunds, cashback, installment conversions) and
    cashback or refunds on an e-wallet. Ordered by date."""
    liab = liability_account_ids(conn)
    wallets = {aid for (aid,) in conn.execute(
        "SELECT id FROM accounts WHERE type='ewallet'")}
    if not liab and not wallets:
        return []
    marks = ",".join("?" * len(liab | wallets))
    rows = conn.execute(
        "SELECT t.id, t.account_id, t.date, t.amount, c.name, t.merchant "
        "FROM transactions t LEFT JOIN categories c ON t.category_id=c.id "
        f"WHERE t.type='income' AND t.account_id IN ({marks}) "
        "ORDER BY t.date, t.id", tuple(liab | wallets)).fetchall()
    return [r[:5] for r in rows
            if r[1] in liab or _WALLET_CREDIT_RE.search(r[5] or "")]


def baseline_income(conn: sqlite3.Connection) -> int:
    """Income baseline from family_profile.monthly_income_total (IDR)."""
    row = conn.execute(
        "SELECT value FROM family_profile WHERE key='monthly_income_total'"
    ).fetchone()
    if not row:
        return 0
    try:
        return int(float(row[0]))
    except (ValueError, TypeError):
        return 0


def monthly_income(conn: sqlite3.Connection, month: str) -> tuple[int, str]:
    """(income, basis) for the month.

    Uses income transactions actually recorded that month ('actual'). Income
    rows on liability accounts are skipped: on a credit card they are refunds or
    cashback, not household income. Transfers (salary moved between your own
    accounts, card bill payments, e-wallet top-ups) are never income. When no
    income was recorded at all — e.g. only card statements have been imported
    so far — falls back to the family_profile figure ('baseline').

    Rental income (income rows on a rental operator account, from owner
    statements) is not part of the baseline: a month with only rental income
    recorded is baseline + rental ('baseline+rental'). E-wallet cashback and
    refunds are skipped like card credits (see spending_credit_rows).
    """
    credits = {r[0] for r in spending_credit_rows(conn) if r[2][:7] == month}
    rental_accounts = rental_account_ids(conn)
    actual = rental = 0
    for tid, aid, amount in conn.execute(
        "SELECT id, account_id, amount FROM transactions "
        "WHERE type='income' AND substr(date,1,7)=?", (month,)
    ):
        if aid in rental_accounts:
            rental += amount
        elif tid not in credits:
            actual += amount
    if actual:
        return int(actual + rental), "actual"
    if rental:
        return baseline_income(conn) + int(rental), "baseline+rental"
    return baseline_income(conn), "baseline"


UNCATEGORIZED = "(uncategorized)"
# How far back a card credit may reach for the purchase it reverses.
CREDIT_MATCH_DAYS = 90


def card_credit_categories(conn: sqlite3.Connection) -> dict[int, tuple[str, int, str]]:
    """{credit transaction id: (date, amount, category name)} for every credit
    on a liability account (refunds, cashback, installment conversions), and
    for cashback or refunds on an e-wallet (see spending_credit_rows).

    These credits reverse spending: a refund cancels a purchase, and an
    installment conversion ('NEW RETAIL PAYMENT PLAN ...CR', 'Convert to IPP')
    takes a purchase off the bill so that it is charged again month by month
    as installments. Ignoring them would count that purchase twice.

    Each credit is attributed to the category of the purchase it reverses: the
    closest earlier charge on the same card for the same amount, within
    CREDIT_MATCH_DAYS, each charge used once. A credit with no such charge
    keeps its own category, else '(uncategorized)'.
    """
    credits = spending_credit_rows(conn)
    used: set[int] = set()
    out = {}
    for cid, aid, day, amount, own_cat in credits:
        candidates = conn.execute(
            "SELECT t.id, c.name FROM transactions t "
            "LEFT JOIN categories c ON t.category_id=c.id "
            "WHERE t.type='expense' AND t.account_id=? AND t.amount=? "
            "AND t.date <= ? AND t.date >= date(?, ?) "
            "ORDER BY t.date DESC, t.id DESC",
            (aid, amount, day, day, f"-{CREDIT_MATCH_DAYS} days")).fetchall()
        match = next(((eid, cat) for eid, cat in candidates if eid not in used), None)
        if match:
            used.add(match[0])
            cat = match[1] or UNCATEGORIZED
        else:
            cat = own_cat or UNCATEGORIZED
        out[cid] = (day, int(amount), cat)
    return out


def category_totals(conn: sqlite3.Connection, month: str) -> dict[str, int]:
    """Net spending per category name for the given month (YYYY-MM): expense
    rows, less card credits posted that month (see card_credit_categories).
    Categories that net to zero are dropped."""
    rows = conn.execute(
        f"SELECT COALESCE(c.name, '{UNCATEGORIZED}') AS name, SUM(t.amount) "
        "FROM transactions t LEFT JOIN categories c ON t.category_id=c.id "
        "WHERE t.type='expense' AND substr(t.date,1,7)=? "
        "GROUP BY name",
        (month,),
    ).fetchall()
    totals = {name: int(total) for name, total in rows}
    for day, amount, cat in card_credit_categories(conn).values():
        if day[:7] == month:
            totals[cat] = totals.get(cat, 0) - amount
    return dict(sorted(((k, v) for k, v in totals.items() if v),
                       key=lambda kv: kv[1], reverse=True))


def budget_status(conn: sqlite3.Connection, month: str,
                  cat_totals: dict[str, int]) -> dict[str, dict]:
    """{category_name: {actual, limit, over}} for categories with a budget."""
    rows = conn.execute(
        "SELECT c.name, b.monthly_limit FROM budgets b "
        "JOIN categories c ON b.category_id=c.id WHERE b.month=?",
        (month,),
    ).fetchall()
    status = {}
    for name, limit in rows:
        actual = cat_totals.get(name, 0)
        status[name] = {"actual": actual, "limit": int(limit),
                        "over": actual > limit}
    return status


def goal_progress(conn: sqlite3.Connection, month: str) -> dict[str, dict]:
    """Cumulative contribution per goal up to and including `month`."""
    rows = conn.execute(
        "SELECT g.name, g.target_amount, g.target_date, "
        "       COALESCE(SUM(CASE WHEN substr(gc.date,1,7) <= ? "
        "                         THEN gc.amount END), 0) AS current "
        "FROM goals g LEFT JOIN goal_contributions gc ON gc.goal_id=g.id "
        "GROUP BY g.id ORDER BY g.priority, g.id",
        (month,),
    ).fetchall()
    out = {}
    for name, target, target_date, current in rows:
        current = int(current)
        target = int(target)
        out[name] = {
            "current": current,
            "target": target,
            "pct": round(current / target, 4) if target else None,
            "target_date": target_date,
        }
    return out


def account_balances(conn: sqlite3.Connection, month: str = "9999-12") -> dict[int, int]:
    """Ledger balance per account as of month-end, for the accounts that count
    toward net worth (a card with a debts row is represented by that row).

    starting_balance + income - expense. Transfers between two ledger accounts
    net to zero, but a card-bill payment to a card represented by its debts row
    has no other side here: the money really leaves the paying account (and the
    debt balance is maintained by hand). An e-wallet top-up moves money from
    the bank to the wallet: each side is applied to its own account. Likewise a transfer to or from an
    account in your own name that is not imported (owner_names, or a reference
    listed in own_account_refs): the money
    really leaves or reaches the bank account, in the direction its DB/CR
    marker says. A time deposit stays in the bank's balance (and net worth)
    while it is open; once more has come back than went in, the difference
    (the interest) is added. A loan instalment or a transfer whose other side
    is not imported, written without a DB/CR marker (untracked_transfer_sign),
    moves the balance in the direction the line says.
    """
    ctx = load_context(conn)
    deposits: dict[int, list[int]] = {}      # account -> [out, back]
    # A card that also has a debts row (matched by name) is represented by that
    # row: otherwise its charges would count once as a negative account balance
    # AND again as the debt. A 'credit' account with no debts row stays in: its
    # ledger (charges minus refunds) is the amount owed.
    debt_names = {r[0].strip().lower() for r in conn.execute("SELECT name FROM debts")}
    accounts = conn.execute("SELECT id, name, type, starting_balance FROM accounts").fetchall()
    excluded = {aid for aid, name, _, _ in accounts if name.strip().lower() in debt_names}
    credit_ids = {aid for aid, _, typ, _ in accounts if typ == "credit"}
    wallet_ids = {aid for aid, _, typ, _ in accounts if typ == "ewallet"}
    rental_accounts = rental_account_ids(conn)
    balances = {aid: sb for aid, _, _, sb in accounts if aid not in excluded}
    for aid, typ, amount, merchant in conn.execute(
        "SELECT account_id, type, amount, merchant FROM transactions "
        "WHERE account_id IS NOT NULL AND substr(date,1,7) <= ?", (month,)
    ):
        if aid not in balances:
            continue
        if typ == "expense":
            balances[aid] -= amount
        elif typ == "income":
            balances[aid] += amount
        elif (typ == "transfer" and excluded and aid not in credit_ids
              and is_card_payment(merchant or "")):
            balances[aid] -= amount
        elif typ == "transfer" and aid in wallet_ids and is_wallet_topup(merchant or ""):
            balances[aid] += amount          # top-up arriving in the wallet
        elif (typ == "transfer" and aid not in wallet_ids and aid not in credit_ids
              and is_wallet_topup(merchant or "", ctx)):
            balances[aid] -= amount          # the bank side of that top-up
        elif (typ == "transfer" and rental_accounts and aid not in rental_accounts
              and is_rental_payout(merchant or "")):
            balances[aid] += amount          # payout arrives from the operator account
        elif (typ == "transfer" and aid not in credit_ids
              and (sign := untracked_transfer_sign(merchant or ""))):
            balances[aid] += sign * amount   # loan instalment / unimported side
        elif (typ == "transfer" and aid not in credit_ids
              and is_owner_transfer(merchant or "", ctx)):
            balances[aid] += bank_direction(merchant or "") * amount
        elif typ == "transfer" and aid not in credit_ids and is_deposit(merchant or ""):
            d = deposits.setdefault(aid, [0, 0])
            d[0 if bank_direction(merchant or "") < 0 else 1] += amount
    for aid, (out, back) in deposits.items():
        balances[aid] += max(0, back - out)
    # The operator account accrues each statement's figures; what it has paid
    # out leaves it (only unpaid statements remain as money owed to you).
    for aid, paid in payouts_paid(conn, month).items():
        if aid in balances:
            balances[aid] -= paid
    return balances


def net_worth(conn: sqlite3.Connection, month: str) -> int:
    """Net worth as of month-end (see docs/PLANNING.md formula).

    accounts (starting_balance +/- transactions up to month end)
    + latest investment valuation per holding
    + current asset estimates
    - outstanding debt balances
    """
    accounts_total = sum(account_balances(conn, month).values())

    # Latest valuation per investment, as of month end.
    latest: dict[int, tuple[str, int]] = {}
    for inv_id, d, mv in conn.execute(
        "SELECT investment_id, date, market_value FROM investment_valuations "
        "WHERE substr(date,1,7) <= ? ORDER BY date", (month,)
    ):
        latest[inv_id] = (d, mv)  # later dates overwrite (query is ordered)
    investments_total = sum(mv for _, mv in latest.values())

    assets_total = conn.execute(
        "SELECT COALESCE(SUM(current_est_value),0) FROM assets").fetchone()[0]
    debts_total = conn.execute(
        "SELECT COALESCE(SUM(current_balance),0) FROM debts").fetchone()[0]

    return int(accounts_total + investments_total + assets_total - debts_total)


def dti_ratio(conn: sqlite3.Connection, income: int) -> float | None:
    """Debt-to-income = sum(monthly_payment) / monthly_income."""
    if not income:
        return None
    payments = conn.execute(
        "SELECT COALESCE(SUM(monthly_payment),0) FROM debts").fetchone()[0]
    return round(payments / income, 4)


def build_snapshot(conn: sqlite3.Connection, month: str) -> dict:
    income, basis = monthly_income(conn, month)
    cat_totals = category_totals(conn, month)
    expense = sum(cat_totals.values())
    savings = income - expense
    return {
        "month": month,
        "total_income": income,
        "income_basis": basis,
        "total_expense": expense,
        "total_savings": savings,
        "savings_rate": round(savings / income, 4) if income else None,
        "net_worth": net_worth(conn, month),
        "dti_ratio": dti_ratio(conn, income),
        "category_totals": cat_totals,
        "budget_status": budget_status(conn, month, cat_totals),
        "goal_progress": goal_progress(conn, month),
    }


def upsert_snapshot(conn: sqlite3.Connection, snap: dict) -> None:
    conn.execute(
        "INSERT INTO snapshots "
        "(month, total_income, income_basis, total_expense, total_savings, "
        " savings_rate, net_worth, dti_ratio, category_totals, budget_status, "
        " goal_progress) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(month) DO UPDATE SET "
        "  total_income=excluded.total_income, income_basis=excluded.income_basis, "
        "  total_expense=excluded.total_expense, "
        "  total_savings=excluded.total_savings, savings_rate=excluded.savings_rate, "
        "  net_worth=excluded.net_worth, dti_ratio=excluded.dti_ratio, "
        "  category_totals=excluded.category_totals, "
        "  budget_status=excluded.budget_status, "
        "  goal_progress=excluded.goal_progress, "
        "  created_at=datetime('now')",
        (
            snap["month"], snap["total_income"], snap["income_basis"],
            snap["total_expense"],
            snap["total_savings"], snap["savings_rate"], snap["net_worth"],
            snap["dti_ratio"], json.dumps(snap["category_totals"]),
            json.dumps(snap["budget_status"]), json.dumps(snap["goal_progress"]),
        ),
    )


def months_with_data(conn: sqlite3.Connection) -> list[str]:
    """Months with household transactions. Rows on a rental operator account
    alone don't make a month (owner statements go back years before your bank
    data; those months would show only rental figures)."""
    rental = rental_account_ids(conn)
    if not rental:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT substr(date,1,7) AS m FROM transactions ORDER BY m")]
    marks = ",".join("?" * len(rental))
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT substr(date,1,7) AS m FROM transactions "
        f"WHERE account_id IS NULL OR account_id NOT IN ({marks}) ORDER BY m", sorted(rental))]


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate monthly snapshots.")
    parser.add_argument("month", nargs="?", help="Month as YYYY-MM")
    parser.add_argument("--all", action="store_true",
                        help="Generate for every month present in transactions")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help=f"SQLite DB path (default: {DEFAULT_DB})")
    parser.add_argument("--show", action="store_true",
                        help="Print the snapshot JSON (what gets sent to Claude)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Compute and show without writing to snapshots")
    args = parser.parse_args()

    conn = connect(args.db)
    try:
        if args.all:
            targets = months_with_data(conn)
            if not targets:
                raise SystemExit("No transactions found; nothing to snapshot.")
        elif args.month:
            if len(args.month) != 7 or args.month[4] != "-":
                raise SystemExit(f"Bad month format: {args.month!r} (want YYYY-MM)")
            targets = [args.month]
        else:
            raise SystemExit("Provide a month (YYYY-MM) or --all.")

        for month in targets:
            snap = build_snapshot(conn, month)
            if not args.dry_run:
                upsert_snapshot(conn, snap)
            action = "computed" if args.dry_run else "wrote"
            rate = snap["savings_rate"]
            rate_str = f"{rate*100:.1f}%" if rate is not None else "n/a"
            print(f"{action} snapshot {month}: "
                  f"income={snap['total_income']:,} ({snap['income_basis']}) "
                  f"expense={snap['total_expense']:,} "
                  f"savings_rate={rate_str} "
                  f"net_worth={snap['net_worth']:,}")
            if args.show:
                print(json.dumps(snap, indent=2, ensure_ascii=False))
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    main()
