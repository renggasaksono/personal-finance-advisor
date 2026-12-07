#!/usr/bin/env python3
"""Which statements are missing or not uploaded yet, per account.

    python scripts/statement_coverage.py            # table for today
    python scripts/statement_coverage.py --today 2026-12-07

Read-only. A statement belongs to the month its period ends in
(`statements.period_end`); `period_start` is often the first transaction date,
not the real start, so it's ignored. For each account (and source type) that
has statements:

- **missing**: months between the first and the latest statement with no
  statement at all (a gap in the uploads).
- **due**: the next statement after the latest one should be out by now but
  isn't imported. Its expected closing date is the latest closing date one
  month on (cards close on the same day every month); a period that ends on
  or after the 25th counts as a month-end statement (banks, e-wallets,
  Travelio owner statements). It's due `GRACE_DAYS` after that date, the time
  a bank usually takes to publish it.

Travelio booking reports are not monthly, so they're left out.
"""
from __future__ import annotations

import argparse
import calendar
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from init_db import DEFAULT_DB  # noqa: E402

GRACE_DAYS = 3
GRACE_BY_SOURCE = {"travelio-statement": 15}   # owner statements come mid-month
NOT_MONTHLY = {"travelio-booking"}
MONTH_END_FROM_DAY = 25


def _month(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _months_between(lo: str, hi: str) -> list[str]:
    y, m = int(lo[:4]), int(lo[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= hi:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def next_period_end(last: date) -> date:
    """Expected closing date of the statement after one that closed on `last`."""
    y, m = (last.year + 1, 1) if last.month == 12 else (last.year, last.month + 1)
    days = calendar.monthrange(y, m)[1]
    if last.day >= MONTH_END_FROM_DAY:
        return date(y, m, days)
    return date(y, m, min(last.day, days))


def statement_status(conn: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """One dict per account/source type with statements, sorted by account name.

    Keys: account, account_id, source_type, first, last (months), last_end
    (date), missing (months), next_end, next_due_from (dates), due (bool),
    status ('missing' | 'due' | 'ok')."""
    today = today or date.today()
    groups: dict[tuple, dict] = {}
    for r in conn.execute(
            "SELECT s.account_id, COALESCE(a.name, '(no account)'), COALESCE(s.source_type, ''), "
            "s.period_end FROM statements s LEFT JOIN accounts a ON a.id = s.account_id "
            "WHERE s.period_end IS NOT NULL"):
        acct_id, name, source, end = r[0], r[1], r[2], r[3]
        if source in NOT_MONTHLY:
            continue
        try:
            d = date.fromisoformat(end[:10])
        except ValueError:
            continue
        g = groups.setdefault((acct_id, source), {"account": name, "ends": set()})
        g["ends"].add(d)
    out = []
    for (acct_id, source), g in groups.items():
        ends = sorted(g["ends"])
        months = {_month(d) for d in ends}
        first, last = _month(ends[0]), _month(ends[-1])
        missing = [m for m in _months_between(first, last) if m not in months]
        nxt = next_period_end(ends[-1])
        due_from = nxt + timedelta(days=GRACE_BY_SOURCE.get(source, GRACE_DAYS))
        due = today >= due_from
        out.append({
            "account": g["account"], "account_id": acct_id, "source_type": source,
            "first": first, "last": last, "last_end": ends[-1].isoformat(),
            "missing": missing, "next_end": nxt.isoformat(),
            "next_due_from": due_from.isoformat(), "due": due,
            "status": "missing" if missing else "due" if due else "ok",
        })
    return sorted(out, key=lambda r: (r["account"].lower(), r["source_type"]))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Missing and not-yet-uploaded statements.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--today", type=date.fromisoformat, default=None)
    args = ap.parse_args(argv)
    conn = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    rows = statement_status(conn, args.today)
    if not rows:
        print("No statements imported yet.")
        return
    for r in rows:
        notes = []
        if r["missing"]:
            notes.append("missing " + ", ".join(r["missing"]))
        if r["due"]:
            notes.append(f"next (closing {r['next_end']}) not uploaded yet")
        print(f"{r['account']:<32} {r['source_type']:<20} {r['first']} – {r['last']}  "
              + ("; ".join(notes) or "up to date"))


if __name__ == "__main__":
    main()
