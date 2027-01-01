#!/usr/bin/env python3
"""Recurring payments and income: the schedule behind a cashflow forecast.

Each row of `recurring_items` is one thing that repeats on a schedule: a bill,
a subscription, a loan instalment, a card bill, salary. `detect` scans the
ledger for merchants paid in several months on a steady day at a steady
amount and prints an `add` command for each one you don't track yet; you
review them and run the ones you want.

A charge billed to a credit card names the card as its account: it becomes
cash out only when the card bill is paid (the card_bill item of that card).

A card_bill item follows its card's latest imported statement (statements.
due_date, balance_due, minimum_payment): the card is the item's account if
that is a card, else the card account named like the item's debt. `list`
then shows the statement's due date and, with --mode statement, its minimum
payment, and flags a due day or debt balance that disagrees with it.

`check` matches each due date against the ledger: a card bill against the
payments its card received (the bank side when the card's next statement
isn't imported), anything else by its pattern. `upcoming` lists dated
payments with each account's running balance, starting from the ledger
balance on the account's last imported day. It only knows what is scheduled:
day-to-day spending and unscheduled transfers between your accounts are not
in it.

Usage:
    python scripts/recurring.py detect                       # since 12 months before the latest row
    python scripts/recurring.py detect --since 2026-01-01 --min-months 4
    python scripts/recurring.py add "Phone" --kind bill --account "Card A" \\
        --day 15 --amount 250rb --mode average --pattern "mobile co"
    python scripts/recurring.py add "Salary" --kind income --account "BCA Checking" \\
        --frequency semimonthly --day 1 --day2 15 --amount 10jt
    python scripts/recurring.py add "Car loan" --kind loan --account "BCA Checking" \\
        --day 25 --amount 3jt --remaining 8 --debt "Car loan"
    python scripts/recurring.py set "Phone" --amount 275rb
    python scripts/recurring.py stop "Salary"                 # no more payments from today
    python scripts/recurring.py stop "Gym" --from 2026-03-01  # ... from a date
    python scripts/recurring.py resume "Salary"               # it's back
    python scripts/recurring.py skip "Phone"                  # leave out the next one only
    python scripts/recurring.py skip "Phone" --on 2026-03-15  # ... or a later one (--undo)
    python scripts/recurring.py add "Fund mortgage account" --kind transfer \\
        --account "Bank B" --to "Mortgage Saver" --day 16 --amount 7jt
    python scripts/recurring.py list
    python scripts/recurring.py check --months 4     # paid / late / missed per month
    python scripts/recurring.py upcoming --days 45   # dated payments + running balances
    python scripts/recurring.py remove "Phone"

Amounts take the same formats as setup.py (15000000, 15jt, 750rb, 'Rp 1.500.000').
All commands take --db (default: data/finance.db). The schedule stays local.
"""
from __future__ import annotations

import argparse
import calendar
import re
import shlex
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from init_db import DEFAULT_DB, connect                       # noqa: E402
from ingest_core import normalize_merchant                     # noqa: E402
from setup import (SetupError, _Parser, _category, _fmt, _get,  # noqa: E402
                   _table, parse_day, parse_idr)

KINDS = ("income", "bill", "subscription", "loan", "card_bill", "transfer")
MODES = ("fixed", "average", "statement")
FREQUENCIES = ("monthly", "semimonthly", "quarterly", "yearly")
_PER_MONTH = {"monthly": 1.0, "semimonthly": 2.0, "quarterly": 1 / 3, "yearly": 1 / 12}
_STEP = {"monthly": 1, "quarterly": 3, "yearly": 12}

# Amounts within this ratio of the smallest in a group are the same item.
AMOUNT_SPREAD = 1.25
# max/min at or below this counts as a fixed amount (allows rounding).
FIXED_SPREAD = 1.02

_LOAN_WORDS = re.compile(r"\b(loan|pinjam|pinjaman|kpr|kpa|cicilan|installment|instalment|"
                         r"angsuran|kredivo|paylater)\b", re.I)
_CARD_WORDS = re.compile(r"(kartu kredit|pembayaran|payment thank|card payment)", re.I)
_SUB_CATEGORIES = {"Subscriptions/Software", "Entertainment"}
# Not a schedule: cash withdrawals, wallet top-ups, and fees/interest (they are
# charged because of a balance, and arrive inside the card bill anyway).
_SKIP_WORDS = re.compile(r"(tarikan atm|top ?up|ewallet|shopeepay)", re.I)
_SKIP_CATEGORIES = {"Bank Fees & Interest"}
# 'INSTALLMENT - 3/12', 'CICILAN BCA KE 03 DARI 12'
_INSTALMENT = re.compile(r"(?:\bke\s*(\d{1,2})\s*dari\s*(\d{1,2}))|(?:\b(\d{1,2})\s*/\s*(\d{1,2})\b)",
                         re.I)


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------

def _query(conn, sql: str, args=()) -> list[sqlite3.Row]:
    """Rows as sqlite3.Row, without touching the connection's own row_factory
    (the dashboard shares its connection)."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute(sql, args).fetchall()


def _items(conn, sql: str, args=()) -> list[dict]:
    """Recurring items as dicts, each with its skipped due dates ("skips")."""
    skips: dict[int, set[str]] = defaultdict(set)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='recurring_skips'").fetchone():
        for item_id, d in conn.execute("SELECT item_id, due_date FROM recurring_skips"):
            skips[item_id].add(d)
    return [{**dict(r), "skips": skips.get(r["id"], set())} for r in _query(conn, sql, args)]


def _iso(d: str | None) -> date | None:
    return date.fromisoformat(d) if d else None


def _clamp(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _add_months(year: int, month: int, n: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + n
    return total // 12, total % 12 + 1


def _g(item, key: str):
    """item[key] for a dict or sqlite3.Row, None when the key is missing."""
    return item[key] if key in item.keys() else None


def last_date(item) -> date | None:
    """Last day `item` can be due: its end date, or the day before it was stopped."""
    stopped = _iso(_g(item, "stopped_from"))
    days = [d for d in (_iso(_g(item, "end_date")),
                        stopped - timedelta(days=1) if stopped else None) if d]
    return min(days) if days else None


def is_skipped(item, due: date) -> bool:
    """Was this payment skipped? An item due once a month (or less) is matched by
    month, so the skip still holds when a card statement moves the due day."""
    skips = _g(item, "skips") or ()
    if (_g(item, "frequency") or "monthly") == "semimonthly":
        return due.isoformat() in skips
    return due.isoformat()[:7] in {d[:7] for d in skips}


def occurrences(item, start: date, end: date) -> list[date]:
    """Due dates of `item` between start and end, inclusive. A due day past the
    end of a month falls on its last day (31 -> 28 Feb). Skipped payments and
    those after the item ends or is stopped are left out."""
    freq = _g(item, "frequency") or "monthly"
    first, last = _iso(_g(item, "start_date")), last_date(item)
    lo = max(start, first) if first else start
    hi = min(end, last) if last else end
    if lo > hi:
        return []
    if freq == "semimonthly":
        days = sorted({item["due_day"], _g(item, "due_day2") or item["due_day"]})
        step, anchor = 1, None
    else:
        days = [item["due_day"]]
        step = _STEP[freq]
        anchor = (first.year * 12 + first.month - 1) if (step > 1 and first) else None
    out = []
    y, m = lo.year, lo.month
    while date(y, m, 1) <= hi:
        if anchor is None or (y * 12 + m - 1 - anchor) % step == 0:
            out.extend(d for d in (_clamp(y, m, day) for day in days)
                       if lo <= d <= hi and not is_skipped(item, d))
        y, m = _add_months(y, m, 1)
    return out


def next_due(item, today: date) -> date | None:
    hits = occurrences(item, today, today + timedelta(days=800))
    return hits[0] if hits else None


def end_after(item, today: date, remaining: int) -> date:
    """Date of the last of `remaining` payments, counting from the next one due."""
    if remaining < 1:
        raise SetupError("--remaining must be at least 1.")
    hits = occurrences({**dict(item), "end_date": None, "stopped_from": None}, today,
                       today + timedelta(days=31 * 12 * remaining + 31))
    if len(hits) < remaining:
        raise SetupError("Could not work out the end date from --remaining.")
    return hits[remaining - 1]


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

def merchant_key(merchant: str | None) -> str:
    """Merchant text with reference numbers removed, so 'TRANSFER 0101/REF:5608'
    and 'TRANSFER 0102/REF:5862' (or 'INSTALLMENT 1/12', '2/12') group together."""
    return " ".join(t for t in normalize_merchant(merchant).split()
                    if not any(ch.isdigit() for ch in t))


# Descriptions are grouped on their first few words (after merchant_key), so a
# label that grows a suffix ('PAYROLL ACME' -> 'PAYROLL ACME LTD') stays one item.
GROUP_WORDS = 4


def group_key(merchant: str | None) -> str:
    return " ".join(merchant_key(merchant).split()[:GROUP_WORDS])


def matches(pattern: str, merchant: str | None) -> bool:
    """A recurring item's pattern matches a description when, with numbers and
    punctuation removed and case ignored, the description contains it."""
    pat = merchant_key(pattern)
    return bool(pat) and pat in merchant_key(merchant)


def _circ(a: int, b: int) -> int:
    d = abs(a - b) % 31
    return min(d, 31 - d)


def typical_day(days: list[int]) -> tuple[int, float]:
    """Day of month closest to all of `days` (wrapping 30 -> 1), and the median
    distance from it: a payment made on the 29th, 30th and 1st is 'day 30'."""
    best = min(range(1, 32), key=lambda c: (sum(_circ(c, d) for d in days), c))
    return best, statistics.median(_circ(best, d) for d in days)


@dataclass
class Candidate:
    account: str
    account_type: str
    ttype: str
    category: str | None
    merchant: str
    pattern: str
    amounts: list[int]
    dates: list[str]
    latest_date: str             # latest transaction date for this account
    frequency: str = "monthly"
    day: int = 1
    day2: int | None = None
    spread: float = 0.0
    tracked: str | None = None
    merchants: list[str] = field(default_factory=list)
    months: int = field(init=False)

    def __post_init__(self):
        self.months = len({d[:7] for d in self.dates})

    @property
    def amount(self) -> int:
        return int(statistics.median(self.amounts))

    @property
    def mode(self) -> str:
        return "fixed" if max(self.amounts) <= min(self.amounts) * FIXED_SPREAD else "average"

    @property
    def last(self) -> str:
        return max(self.dates)

    @property
    def stopped(self) -> bool:
        """No payment in the last two months the account has data for, or an
        instalment plan whose last payment has been made."""
        if self.instalment and self.instalment[0] == self.instalment[1]:
            return True
        if self.end_date and self.end_date < self.latest_date:
            return True           # plan should have ended by now
        y, m = map(int, self.latest_date[:7].split("-"))
        y, m = _add_months(y, m, -1)
        return self.last[:7] < f"{y:04d}-{m:02d}"

    @property
    def kind(self) -> str:
        text = f"{self.merchant} {self.category or ''}"
        if self.ttype == "income":
            return "income"
        if self.ttype == "transfer":
            return "card_bill" if _CARD_WORDS.search(text) else (
                "loan" if _LOAN_WORDS.search(text) else "transfer")
        if self.category == "Cicilan (Loan/Mortgage)" or _LOAN_WORDS.search(text):
            return "loan"
        if self.category in _SUB_CATEGORIES:
            return "subscription"
        return "bill"

    @property
    def instalment(self) -> tuple[int, int] | None:
        """(paid, total) from the latest description, e.g. 'KE 15 DARI 24'."""
        latest = max(zip(self.dates, self.merchants))[1]
        m = _INSTALMENT.search(latest)
        if not m:
            return None
        n, total = (int(m.group(1)), int(m.group(2))) if m.group(1) else (
            int(m.group(3)), int(m.group(4)))
        return (n, total) if 0 < n <= total <= 60 else None

    @property
    def end_date(self) -> str | None:
        """Last payment of an instalment plan, from the latest one seen."""
        inst = self.instalment
        if not inst:
            return None
        last = date.fromisoformat(self.last)
        y, m = _add_months(last.year, last.month, inst[1] - inst[0])
        return _clamp(y, m, self.day).isoformat()

    @property
    def name(self) -> str:
        return self.pattern.title()[:32]

    def add_command(self, name: str | None = None) -> str:
        parts = ["add", name or self.name, "--kind", self.kind, "--account", self.account,
                 "--day", str(self.day)]
        if self.frequency != "monthly":
            parts += ["--frequency", self.frequency]
        if self.day2:
            parts += ["--day2", str(self.day2)]
        parts += ["--amount", str(self.amount), "--mode", self.mode,
                  "--pattern", self.pattern]
        if self.category:
            parts += ["--category", self.category]
        if self.end_date:
            parts += ["--end", self.end_date]
        return ".venv/bin/python scripts/recurring.py " + " ".join(shlex.quote(p) for p in parts)


def _cluster(rows: list[tuple]) -> list[list[tuple]]:
    """Split rows (amount first) into groups whose amounts are within AMOUNT_SPREAD."""
    groups: list[list[tuple]] = []
    for r in sorted(rows, key=lambda r: r[0]):
        if groups and r[0] <= groups[-1][0][0] * AMOUNT_SPREAD:
            groups[-1].append(r)
        else:
            groups.append([r])
    return groups


def _shape(dates: list[str], months: int) -> tuple[str, int, int | None, float] | None:
    """Frequency, day(s) and day spread of one group, or None if it isn't regular."""
    days = [int(d[8:10]) for d in dates]
    per_month = Counter(d[:7] for d in dates)
    if 1.8 * months <= len(dates) <= 2.2 * months and \
            sum(1 for c in per_month.values() if c == 2) >= months / 2:
        # Twice a month: split the days into the two groups that are tightest.
        best = None
        for cut in range(2, 32):
            lo = [d for d in days if d < cut]
            hi = [d for d in days if d >= cut]
            if len(lo) < months / 2 or len(hi) < months / 2:
                continue
            (d1, s1), (d2, s2) = typical_day(lo), typical_day(hi)
            if best is None or max(s1, s2) < best[3]:
                best = ("semimonthly", d1, d2, max(s1, s2))
        if best and best[1] != best[2]:
            return best
        return None
    if len(dates) > 1.5 * months:
        return None               # several a month: everyday spending, not a schedule
    day, spread = typical_day(days)
    return "monthly", day, None, spread


def _tracked_items(conn) -> list[sqlite3.Row]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='recurring_items'").fetchone():
        return []
    return _query(conn, "SELECT name, account_id, amount, match_pattern FROM recurring_items "
                        "WHERE active=1 AND match_pattern IS NOT NULL")


def _tracking(items, account_id: int, merchant: str, amount: int) -> str | None:
    for it in items:
        if it["account_id"] not in (None, account_id):
            continue
        if not matches(it["match_pattern"], merchant):
            continue
        if it["amount"] and not (it["amount"] / AMOUNT_SPREAD <= amount
                                 <= it["amount"] * AMOUNT_SPREAD):
            continue
        return it["name"]
    return None


def detect(conn, since: str | None = None, min_months: int = 3, min_amount: int = 50_000,
           max_spread: float = 4, include_stopped: bool = False,
           include_tracked: bool = False, transfers: bool = False) -> list[Candidate]:
    """Groups of transactions that look like a schedule, best first.

    Transfers are left out unless they pay a card or a loan (`transfers=True`
    keeps them all), and so are refunds on a card, varying amounts in a
    'variable' category (groceries, shopping), rows on a rental
    operator's account (its payout is what reaches the bank), withdrawals,
    wallet top-ups and fees/interest."""
    if since is None:
        latest = conn.execute("SELECT MAX(date) FROM transactions").fetchone()[0]
        if latest is None:
            return []
        y, m = _add_months(int(latest[:4]), int(latest[5:7]), -11)
        since = f"{y:04d}-{m:02d}-01"
    latest_by_acct = dict(conn.execute(
        "SELECT account_id, MAX(date) FROM transactions GROUP BY account_id"))
    rows = conn.execute(
        "SELECT t.amount, t.date, t.merchant, t.type, t.account_id, a.name, a.type, c.name, "
        "c.type "
        "FROM transactions t JOIN accounts a ON a.id = t.account_id "
        "LEFT JOIN categories c ON c.id = t.category_id "
        "WHERE t.date >= ? AND ABS(t.amount) >= ? AND t.merchant IS NOT NULL",
        (since, min_amount)).fetchall()
    operator_accounts = {r[0] for r in conn.execute(
        "SELECT account_id FROM properties WHERE account_id IS NOT NULL")}
    groups: dict[tuple, list[tuple]] = defaultdict(list)
    for amount, d, merch, ttype, acct_id, acct, acct_type, cat, cat_type in rows:
        if acct_id in operator_accounts or cat in _SKIP_CATEGORIES or _SKIP_WORDS.search(merch):
            continue
        if acct_type == "credit" and ttype != "expense" and not _CARD_WORDS.search(merch):
            continue              # refunds and credits on a card
        if ttype == "transfer" and not transfers and not (
                _CARD_WORDS.search(merch) or _LOAN_WORDS.search(merch)):
            continue
        key = group_key(merch)
        if key:
            groups[(acct_id, ttype, key)].append(
                (abs(amount), d, merch, acct, acct_type, cat, cat_type))
    tracked = _tracked_items(conn)

    out = []
    for (acct_id, ttype, _), grp in groups.items():
        for cl in _cluster(grp):
            dates = [r[1] for r in cl]
            months = len({d[:7] for d in dates})
            if months < min_months:
                continue
            shape = _shape(dates, months)
            if shape is None or shape[3] > max_spread:
                continue
            merchant = Counter(r[2] for r in cl).most_common(1)[0][0]
            key = Counter(group_key(r[2]) for r in cl).most_common(1)[0][0]
            cat = Counter(r[5] for r in cl).most_common(1)[0][0]
            c = Candidate(account=cl[0][3], account_type=cl[0][4], ttype=ttype, category=cat,
                          merchant=merchant, pattern=key,
                          amounts=[r[0] for r in cl], dates=dates,
                          merchants=[r[2] for r in cl],
                          latest_date=latest_by_acct[acct_id],
                          frequency=shape[0], day=shape[1], day2=shape[2], spread=shape[3])
            if (Counter(r[6] for r in cl).most_common(1)[0][0] == "variable"
                    and c.mode != "fixed" and c.kind != "loan"):
                continue          # everyday spending that happens to repeat
            c.tracked = _tracking(tracked, acct_id, merchant, c.amount)
            if c.tracked and not include_tracked:
                continue
            if c.stopped and not include_stopped:
                continue
            out.append(c)
    out.sort(key=lambda c: (c.stopped, -c.months, c.spread, -c.amount))
    return out


def detect_cmd(conn, a) -> None:
    since = parse_day(a.since) if a.since else None
    found = detect(conn, since, a.min_months, parse_idr(a.min_amount), a.max_spread,
                   a.stopped, a.all, a.transfers)
    if not found:
        print("No new recurring payments found.")
        return
    _table(["#", "account", "kind", "day", "amount", "mode", "months", "last", "ends",
            "status", "merchant"],
           [(i, c.account, c.kind, f"{c.day}/{c.day2}" if c.day2 else
             (f"{c.day}±{c.spread:g}" if c.spread else str(c.day)),
             _fmt(c.amount), c.mode, c.months, c.last, c.end_date or "-",
             f"tracked: {c.tracked}" if c.tracked else ("stopped?" if c.stopped else "new"),
             c.merchant[:40])
            for i, c in enumerate(found, 1)], {0, 4, 6})
    print("\nReview, rename and run the ones you want to track:\n")
    seen = Counter()
    for i, c in enumerate(found, 1):
        if c.tracked:
            continue
        seen[c.name.lower()] += 1
        name = c.name if seen[c.name.lower()] == 1 else f"{c.name} {seen[c.name.lower()]}"
        print(f"# {i}\n{c.add_command(name)}")


# --------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------

def _row(conn, name: str) -> dict:
    found = _items(conn, "SELECT * FROM recurring_items WHERE name = ? COLLATE NOCASE",
                   (name,))
    row = found[0] if found else None
    if row is None:
        known = [r[0] for r in conn.execute("SELECT name FROM recurring_items ORDER BY name")]
        raise SetupError(f"No recurring item named {name!r}. Known: {known or 'none yet'}")
    return row


def _day(raw: int | None, flag: str) -> int | None:
    if raw is not None and not 1 <= raw <= 31:
        raise SetupError(f"{flag} is a day of the month (1-31), got {raw}")
    return raw


def _values(conn, a) -> dict:
    vals = {}
    if a.kind is not None:
        vals["kind"] = a.kind
    if a.account is not None:
        vals["account_id"] = _get(conn, "accounts", a.account)[0] if a.account else None
    if a.to is not None:
        vals["to_account_id"] = _get(conn, "accounts", a.to)[0] if a.to else None
    if a.category is not None:
        vals["category_id"] = _category(conn, a.category)[0] if a.category else None
    if a.amount is not None:
        vals["amount"] = parse_idr(a.amount) if a.amount else None
    if a.mode is not None:
        vals["amount_mode"] = a.mode
    if a.frequency is not None:
        vals["frequency"] = a.frequency
    if a.day is not None:
        vals["due_day"] = _day(a.day, "--day")
    if a.day2 is not None:
        vals["due_day2"] = _day(a.day2, "--day2") or None
    if a.start is not None:
        vals["start_date"] = parse_day(a.start) if a.start else None
    if a.end is not None:
        vals["end_date"] = parse_day(a.end) if a.end else None
    if a.debt is not None:
        vals["debt_id"] = _get(conn, "debts", a.debt)[0] if a.debt else None
    if a.pattern is not None:
        vals["match_pattern"] = a.pattern or None
    if a.notes is not None:
        vals["notes"] = a.notes
    if getattr(a, "active", None) is not None:
        vals["active"] = int(a.active)
    return vals


def _check(item: dict) -> None:
    if item.get("to_account_id") and item.get("kind") != "transfer":
        raise SetupError("--to is only for --kind transfer (money moved between "
                         "your own accounts).")
    if item.get("to_account_id") and item.get("to_account_id") == item.get("account_id"):
        raise SetupError("--to is the same account as --account.")
    if item["frequency"] == "semimonthly" and not item.get("due_day2"):
        raise SetupError("A semimonthly item needs --day2 (its second day of the month).")
    if item["frequency"] != "semimonthly" and item.get("due_day2"):
        raise SetupError("--day2 is only for --frequency semimonthly.")
    if item["frequency"] in ("quarterly", "yearly") and not item.get("start_date"):
        raise SetupError(f"A {item['frequency']} item needs --start (the date of one "
                         "payment), which sets the months it falls in.")
    if item.get("start_date") and item.get("end_date") and item["end_date"] < item["start_date"]:
        raise SetupError("--end is before --start.")


def _apply_remaining(item: dict, a, today: date) -> None:
    if a.remaining is None:
        return
    if a.end is not None:
        raise SetupError("Pass --end or --remaining, not both.")
    item["end_date"] = end_after(item, today, a.remaining).isoformat()


def add_cmd(conn, a, today: date | None = None) -> None:
    today = today or date.today()
    if conn.execute("SELECT 1 FROM recurring_items WHERE name = ? COLLATE NOCASE",
                    (a.name,)).fetchone():
        raise SetupError(f"Recurring item {a.name!r} already exists (use 'set').")
    if a.kind is None or a.day is None:
        raise SetupError("add needs --kind and --day.")
    vals = {"frequency": "monthly", "amount_mode": "fixed", **_values(conn, a)}
    if vals["amount_mode"] != "statement" and vals.get("amount") is None:
        raise SetupError("add needs --amount (or --mode statement for a card bill).")
    item = {"start_date": None, "end_date": None, "due_day2": None, **vals}
    _check(item)
    _apply_remaining(item, a, today)
    item = {k: v for k, v in item.items() if v is not None}
    cols = ["name"] + list(item)
    conn.execute(f"INSERT INTO recurring_items ({', '.join(cols)}) "
                 f"VALUES ({', '.join('?' * len(cols))})", [a.name] + list(item.values()))
    nd = next_due(item, today)
    print(f"Added {a.kind} {a.name!r}"
          + (f": {item['amount']:,}" if item.get("amount") else "")
          + f", next due {nd or '-'}"
          + (f", last {item['end_date']}" if item.get("end_date") else "") + ".")


def set_cmd(conn, a, today: date | None = None) -> None:
    today = today or date.today()
    row = _row(conn, a.name)
    vals = _values(conn, a)
    if a.rename:
        vals["name"] = a.rename
    item = {**dict(row), **vals}
    _check(item)
    if a.remaining is not None:
        _apply_remaining(item, a, today)
        vals["end_date"] = item["end_date"]
    if not vals:
        raise SetupError("Nothing to change.")
    conn.execute(f"UPDATE recurring_items SET {', '.join(f'{c}=?' for c in vals)} WHERE id=?",
                 list(vals.values()) + [row["id"]])
    print(f"Updated {row['name']!r}: " + ", ".join(
        f"{k}={_fmt(v) if isinstance(v, int) and k == 'amount' else v}"
        for k, v in vals.items()) + ".")


def _need_stop_tables(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(recurring_items)")}
    if "stopped_from" not in cols or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='recurring_skips'").fetchone():
        raise SetupError("This DB can't store stops and skips yet: run scripts/migrate.py first.")


def stop_cmd(conn, a, today: date | None = None) -> None:
    """No payments from a date on. The item, its past and its own end date stay."""
    _need_stop_tables(conn)
    today = today or date.today()
    row = _row(conn, a.name)
    day = parse_day(a.from_) if a.from_ else today.isoformat()
    conn.execute("UPDATE recurring_items SET stopped_from=? WHERE id=?", (day, row["id"]))
    print(f"Stopped {row['name']!r}: no payments from {day}. "
          f"Undo with: recurring.py resume {shlex.quote(row['name'])}")


def resume_cmd(conn, a, today: date | None = None) -> None:
    """Undo stop (or --inactive). Payments due while it was stopped become skips,
    so `check` doesn't call them missed."""
    _need_stop_tables(conn)
    today = today or date.today()
    row = _row(conn, a.name)
    if not row["stopped_from"] and row["active"]:
        raise SetupError(f"{row['name']!r} isn't stopped.")
    day = _iso(parse_day(a.from_)) if a.from_ else today
    back = {**row, "stopped_from": None}
    gap = []
    if row["stopped_from"]:
        gap = occurrences(back, _iso(row["stopped_from"]), day - timedelta(days=1))
    conn.executemany("INSERT OR IGNORE INTO recurring_skips (item_id, due_date) VALUES (?,?)",
                     [(row["id"], d.isoformat()) for d in gap])
    conn.execute("UPDATE recurring_items SET stopped_from=NULL, active=1 WHERE id=?",
                 (row["id"],))
    back["skips"] = row["skips"] | {d.isoformat() for d in gap}
    due = due_for(conn, back, today).date
    print(f"Resumed {row['name']!r}: " + (
        f"next due {due}." if due else
        f"but its last payment was {row['end_date']}. Set a later one with "
        f"recurring.py set {shlex.quote(row['name'])} --end DATE."))


def skip_cmd(conn, a, today: date | None = None) -> None:
    """Leave out one payment: the next one due, or the one on --on DATE."""
    _need_stop_tables(conn)
    today = today or date.today()
    row = _row(conn, a.name)
    on = _iso(parse_day(a.on)) if a.on else None
    if a.undo:
        gone = [d for d in sorted(row["skips"])
                if (is_skipped({**row, "skips": {d}}, on) if on else d >= today.isoformat())]
        if not gone:
            raise SetupError(f"{row['name']!r} has no skipped payment "
                             + (f"on {on}." if on else "ahead."))
        conn.executemany("DELETE FROM recurring_skips WHERE item_id=? AND due_date=?",
                         [(row["id"], d) for d in gone])
        print(f"{row['name']!r} is due again on {', '.join(gone)}.")
        return
    if not row["active"]:
        raise SetupError(f"{row['name']!r} is inactive.")
    if on is None:
        due = due_for(conn, row, today).date
        if due is None:
            raise SetupError(f"{row['name']!r} has no payment ahead to skip.")
    else:
        hits = [d for d, _, _ in _item_flows(conn, row, min(on, today),
                                             max(on, today) + timedelta(days=31)) if d == on]
        if not hits:
            raise SetupError(f"{row['name']!r} isn't due on {on} (next due: "
                             f"{due_for(conn, row, today).date or '-'}).")
        due = on
    conn.execute("INSERT OR IGNORE INTO recurring_skips (item_id, due_date) VALUES (?,?)",
                 (row["id"], due.isoformat()))
    after = due_for(conn, {**row, "skips": row["skips"] | {due.isoformat()}}, today).date
    print(f"Skipped {row['name']!r} on {due}; next due {after or '-'}. "
          f"Undo with: recurring.py skip {shlex.quote(row['name'])} --on {due} --undo")


def remove_cmd(conn, a) -> None:
    row = _row(conn, a.name)
    conn.execute("DELETE FROM recurring_items WHERE id=?", (row["id"],))
    print(f"Removed {row['name']!r}.")


# --------------------------------------------------------------------------
# Card bills: dates and amounts from the imported statements
# --------------------------------------------------------------------------

@dataclass
class Due:
    """The next payment of an item: when, how much, and where that came from.
    source: 'schedule' (the item's own day and amount), 'statement' (the latest
    card statement's due date) or 'estimated' (that statement is already due
    and the next one isn't imported: its due day, carried a month on)."""
    date: date | None
    amount: int | None
    source: str = "schedule"
    bill: dict | None = None


def card_account_id(conn, item) -> int | None:
    """The card a card_bill item pays: its own account if that is a card, else
    the card account named like its debt (the debts-row convention)."""
    acct = _g(item, "account_id")
    if acct is not None:
        row = conn.execute("SELECT type FROM accounts WHERE id=?", (acct,)).fetchone()
        if row and row[0] == "credit":
            return acct
    if _g(item, "debt_id") is not None:
        row = conn.execute(
            "SELECT a.id FROM debts d JOIN accounts a ON a.name = d.name COLLATE NOCASE "
            "WHERE d.id = ? AND a.type = 'credit'", (item["debt_id"],)).fetchone()
        if row:
            return row[0]
    return None


def latest_bill(conn, card_id: int) -> dict | None:
    row = conn.execute(
        "SELECT statement_date, due_date, balance_due, minimum_payment FROM statements "
        "WHERE account_id = ? AND due_date IS NOT NULL "
        "ORDER BY due_date DESC LIMIT 1", (card_id,)).fetchone()
    if row is None:
        return None
    return dict(zip(("statement_date", "due_date", "balance_due", "minimum_payment"), row))


def due_for(conn, item, today: date) -> Due:
    """Next payment of an item. A card bill follows its card's latest statement;
    with amount mode 'statement' its amount is that statement's minimum."""
    amount = _g(item, "amount")
    if _g(item, "kind") != "card_bill":
        return Due(next_due(item, today), amount)
    card = card_account_id(conn, item)
    bill = latest_bill(conn, card) if card is not None else None
    if bill is None:
        return Due(next_due(item, today), amount)
    due = date.fromisoformat(bill["due_date"])
    last = last_date(item)
    wanted = due >= today and not is_skipped(item, due) and not (last and due > last)
    use_minimum = _g(item, "amount_mode") == "statement" or amount is None
    if wanted:
        return Due(due, bill["minimum_payment"] if use_minimum else amount, "statement", bill)
    projected = next_due({**dict(item), "due_day": due.day,
                          "start_date": (due + timedelta(days=1)).isoformat()}, today)
    return Due(projected, amount if amount is not None else bill["minimum_payment"],
               "estimated", bill)


def _card_notes(conn, rows, today: date) -> list[str]:
    notes = []
    for r in rows:
        if r["kind"] != "card_bill" or not r["active"]:
            continue
        due = due_for(conn, r, today)
        if due.date is None:
            continue              # stopped or ended
        b = due.bill
        if b is None:
            notes.append(f"{r['name']}: no imported statement with a due date "
                         "(ingest_pdf.py --backfill fills older ones).")
            continue
        line = (f"{r['name']}: statement closed {b['statement_date'] or '-'}, due "
                f"{b['due_date']}, balance {_fmt(b['balance_due'])}, "
                f"minimum {_fmt(b['minimum_payment'])}")
        stmt_day = int(b["due_date"][8:10])
        if stmt_day != r["due_day"]:
            line += (f". The statement is due on day {stmt_day}, this item on day "
                     f"{r['due_day']}: recurring.py set {shlex.quote(r['name'])} "
                     f"--day {stmt_day}")
        if due.source == "estimated":
            line += ". That due date has passed; the next statement isn't imported yet"
        if (b["minimum_payment"] and due.amount is not None
                and due.amount < b["minimum_payment"]):
            line += f". Planned {_fmt(due.amount)} is below the minimum"
        if r["debt_id"] is not None and b["balance_due"] is not None:
            debt = conn.execute("SELECT name, current_balance FROM debts WHERE id=?",
                                (r["debt_id"],)).fetchone()
            if debt and debt[1] != b["balance_due"]:
                line += (f". Debt {debt[0]!r} says {_fmt(debt[1])}: setup.py debt set "
                         f"{shlex.quote(debt[0])} --balance {b['balance_due']}")
        notes.append(line + ".")
    return notes


def list_cmd(conn, a, today: date | None = None) -> None:
    today = today or date.today()
    rows = _items(
        conn,
        "SELECT r.*, a.name AS account, a.type AS account_type FROM recurring_items r "
        "LEFT JOIN accounts a ON a.id = r.account_id "
        + ("" if a.all else "WHERE r.active = 1 ")
        + "ORDER BY r.kind = 'income' DESC, r.due_day, r.name")
    hidden = [] if a.all else [
        r["name"] for r in rows if r.get("stopped_from") and r["stopped_from"] <= today.isoformat()]
    rows = [r for r in rows if r["name"] not in hidden]
    if hidden:
        print(f"Stopped ('resume' brings one back): {', '.join(hidden)}\n")
    if not rows:
        if not hidden:
            print("No recurring items yet. Run 'recurring.py detect' for suggestions.")
        return
    table = []
    totals = defaultdict(float)
    marks = {"schedule": "", "statement": " (stmt)", "estimated": " (est.)"}
    for r in rows:
        due = due_for(conn, r, today) if r["active"] else Due(None, r["amount"])
        ended = r["end_date"] and r["end_date"] < today.isoformat()
        day = f"{r['due_day']}/{r['due_day2']}" if r["due_day2"] else str(r["due_day"])
        when = (f"{due.date}{marks[due.source]}" if due.date
                else ("ended" if ended else "-"))
        table.append((r["name"], r["kind"], r["account"] or "-", r["frequency"], day,
                      _fmt(due.amount), r["amount_mode"], when,
                      r["end_date"] or "-",
                      "inactive" if not r["active"] else
                      f"stops {r['stopped_from']}" if r.get("stopped_from") else ""))
        if r["active"] and due.date and due.amount:
            monthly = due.amount * _PER_MONTH[r["frequency"]]
            if r["kind"] == "income":
                totals["in"] += monthly
            elif r["account_type"] == "credit" and r["kind"] != "card_bill":
                totals["card"] += monthly   # paid later, through the card bill
            else:
                totals["out"] += monthly
    _table(["name", "kind", "account", "every", "day", "amount", "mode", "next due",
            "last", ""], table, {5})
    print(f"\nPer month: income {totals['in']:,.0f}; paid from bank/e-wallet "
          f"{totals['out']:,.0f}; charged to cards {totals['card']:,.0f} "
          "(paid through the card bills).")
    notes = _card_notes(conn, rows, today)
    if notes:
        print("\nCard bills (from the latest imported statement):")
        for n in notes:
            print(f"  - {n}")


# --------------------------------------------------------------------------
# check: was each payment made, on time, in full?
# --------------------------------------------------------------------------

# Days a payment may land after its due day before it counts as late. A card
# bill has none: paying after the due date is what brings the late fee.
GRACE_DAYS = 3
# How far an amount may stray before it is flagged, by amount mode.
AMOUNT_TOLERANCE = {"fixed": 0.05, "average": 0.35}


@dataclass
class Payment:
    due: date
    expected: int | None
    status: str                    # ok / late / missed / pending / low / high
    paid: int = 0
    paid_date: date | None = None
    days_late: int = 0
    minimum: bool = False          # expected is a statement's minimum payment
    paid_from: str | None = None   # matched on another account than the item's


def _due_dates(conn, item, start: date, end: date) -> list[tuple[date, int | None, bool]]:
    """(due date, expected amount, expected-is-a-minimum) between start and end.
    A card bill uses its card's statements where they exist."""
    if item["kind"] == "card_bill":
        card = card_account_id(conn, item)
        if card is not None:
            rows = conn.execute(
                "SELECT due_date, minimum_payment FROM statements WHERE account_id = ? "
                "AND due_date BETWEEN ? AND ? ORDER BY due_date",
                (card, start.isoformat(), end.isoformat())).fetchall()
            if rows:
                last = last_date(item)
                return [(date.fromisoformat(d), m, True) for d, m in rows
                        if not last or date.fromisoformat(d) <= last]
    return [(d, item["amount"], False) for d in occurrences(item, start, end)]


def _windows(dues: list[date]) -> list[tuple[date, date]]:
    """Each due date's matching window: halfway to its neighbours (15 days out
    at the ends, 7 for dues less than three weeks apart)."""
    out = []
    for i, d in enumerate(dues):
        prev_gap = (d - dues[i - 1]).days if i else None
        next_gap = (dues[i + 1] - d).days if i + 1 < len(dues) else None
        gap = prev_gap or next_gap or 30
        edge = 7 if gap < 21 else 15
        lo = d - timedelta(days=prev_gap // 2 if prev_gap else edge)
        hi = d + timedelta(days=(next_gap - 1) // 2 if next_gap else edge)
        out.append((lo, hi))
    return out


def _hits(conn, item, lo: date, hi: date) -> tuple[list, list, int | None]:
    """Ledger rows paying `item` between lo and hi: (date, amount, account name)
    on the item's own account, the same on other accounts, and the account
    whose data decides 'missed'.

    A card bill whose card has a ledger is matched on the card itself: a
    payment received there (a transfer row) is the bill being paid, whichever
    account it came from. Anything else is matched by its pattern."""
    span = (lo.isoformat(), hi.isoformat())
    card = card_account_id(conn, item) if item["kind"] == "card_bill" else None
    if card is not None and conn.execute(
            "SELECT 1 FROM transactions WHERE account_id = ? LIMIT 1", (card,)).fetchone():
        rows = conn.execute(
            "SELECT date, amount FROM transactions WHERE account_id = ? "
            "AND type = 'transfer' AND date BETWEEN ? AND ?", (card, *span)).fetchall()
        on_card = [(date.fromisoformat(d), amt, None) for d, amt in rows]
        # The bank side, for when the card's next statement isn't imported yet.
        own, other, _ = _pattern_hits(conn, item, span)
        acct_name = conn.execute("SELECT name FROM accounts WHERE id=?",
                                 (item["account_id"],)).fetchone()
        own_name = acct_name[0] if acct_name else None
        return on_card, [(d, a, n or own_name) for d, a, n in own] + other, card
    if not item["match_pattern"]:
        return [], [], None
    own, other, _ = _pattern_hits(conn, item, span)
    return own, other, item["account_id"]


def _pattern_hits(conn, item, span) -> tuple[list, list, None]:
    if not item["match_pattern"]:
        return [], [], None
    rows = conn.execute(
        "SELECT t.date, t.amount, t.merchant, t.account_id, a.name FROM transactions t "
        "LEFT JOIN accounts a ON a.id = t.account_id WHERE t.date BETWEEN ? AND ?",
        span).fetchall()
    own, other = [], []
    for d, amt, merch, acct, name in rows:
        if not matches(item["match_pattern"], merch):
            continue
        hit = (date.fromisoformat(d), amt, name)
        if item["account_id"] is None or acct == item["account_id"]:
            own.append((hit[0], amt, None))
        else:
            other.append(hit)
    return own, other, None


def payment_status(conn, item, start: date, end: date) -> list[Payment]:
    """Each due date of `item` from start to end, matched against the ledger:
    every matching row in the due date's window counts, so a loan posted as
    principal + interest rows is one payment. When the item's own account has
    nothing in a window, a match on another account is used (and named)."""
    # Skipped dues still get a window (so a neighbour's doesn't widen), but no result.
    dues = _due_dates(conn, {**dict(item), "skips": ()}, start, end)
    if not dues:
        return []
    windows = _windows([d for d, _, _ in dues])
    own, other, data_acct = _hits(conn, item, windows[0][0], windows[-1][1])
    if not own and not other and data_acct is None and not item["match_pattern"]:
        return []
    data_end = conn.execute(
        "SELECT MAX(date) FROM transactions" + (" WHERE account_id = ?" if data_acct else ""),
        (data_acct,) if data_acct else ()).fetchone()[0]
    data_end = date.fromisoformat(data_end) if data_end else None
    grace = 0 if item["kind"] == "card_bill" else GRACE_DAYS
    tol = AMOUNT_TOLERANCE.get(item["amount_mode"], 0.35)
    out = []
    for (due, expected, is_min), (lo, hi) in zip(dues, windows):
        if is_skipped(item, due):
            continue
        mine = sorted((d, a) for d, a, _ in own if lo <= d <= hi)
        paid_from = None
        if not mine:
            alt = [(d, a, n) for d, a, n in other if lo <= d <= hi]
            if alt:
                item_acct = conn.execute("SELECT name FROM accounts WHERE id=?",
                                         (item["account_id"],)).fetchone()
                item_acct = item_acct[0] if item_acct else None
                alt.sort(key=lambda h: (h[2] != item_acct, h[0]))
                paid_from = alt[0][2]
                mine = [(d, a) for d, a, n in alt if n == paid_from]
                if paid_from == item_acct:
                    paid_from = None    # the item's own account (bank side of a card bill)
        if not mine:
            settled = data_end is not None and data_end >= due + timedelta(days=grace)
            out.append(Payment(due, expected, "missed" if settled else "pending",
                               minimum=is_min))
            continue
        paid = sum(a for _, a in mine)
        first = mine[0][0]
        late = (first - due).days
        status = "late" if late > grace else "ok"
        if expected:
            if is_min and paid < expected:
                status = "low" if status == "ok" else "late+low"
            elif not is_min and abs(paid - expected) > expected * tol:
                flag = "low" if paid < expected else "high"
                status = flag if status == "ok" else f"late+{flag}"
        out.append(Payment(due, expected, status, paid, first, max(late, 0), is_min,
                           paid_from))
    return out


def _month_back(d: date, n: int) -> date:
    y, m = _add_months(d.year, d.month, -n)
    return date(y, m, 1)


STATUS_RANK = {"ok": 0, "pending": 1, "high": 2, "low": 3, "late": 4, "late+high": 5,
               "late+low": 6, "missed": 7}


def check_grid(conn, today: date, months: int, item: str | None = None) -> dict:
    """Payment status of every active item per month, from `months` months back
    to today: {"months": [...], "items": [{name, kind, cells: {month: Payment}}],
    "needs_look": [(name, Payment)], "unmatched": [names]}. A month with
    several dues keeps the worst one; needs_look lists every payment that is
    not ok or pending."""
    start = _month_back(today, months)
    items = _items(
        conn,
        "SELECT * FROM recurring_items WHERE active = 1"
        + (" AND name = ? COLLATE NOCASE" if item else "")
        + " ORDER BY kind = 'income' DESC, due_day, name",
        (item,) if item else ())
    if not items:
        raise SetupError(f"No active recurring item named {item!r}." if item
                         else "No recurring items yet.")
    month_keys = []
    y, m = start.year, start.month
    while date(y, m, 1) <= today:
        month_keys.append(f"{y:04d}-{m:02d}")
        y, m = _add_months(y, m, 1)
    out = {"months": month_keys, "items": [], "needs_look": [], "unmatched": []}
    for it in items:
        pays = payment_status(conn, it, start, today)
        if not pays and not it["match_pattern"]:
            out["unmatched"].append(it["name"])
            continue
        cells: dict[str, Payment] = {}
        for p in pays:
            key = p.due.isoformat()[:7]
            if key not in cells or STATUS_RANK[p.status] > STATUS_RANK[cells[key].status]:
                cells[key] = p
            if p.status not in ("ok", "pending"):
                out["needs_look"].append((it["name"], p))
        out["items"].append({"name": it["name"], "kind": it["kind"], "cells": cells,
                             "payments": pays})
    return out


def check_cmd(conn, a, today: date | None = None) -> None:
    today = today or date.today()
    grid = check_grid(conn, today, a.months, a.item)
    months = grid["months"]
    table, details = [], []
    paid_elsewhere: set[tuple[str, str]] = set()
    for row in grid["items"]:
        for p in row["payments"]:
            if p.paid_from:
                paid_elsewhere.add((row["name"], p.paid_from))

        def cell(p):
            if p is None:
                return ""
            text = (p.status.replace("late", f"late {p.days_late}d")
                    if p.status.startswith("late") else p.status)
            return text + ("*" if p.paid_from else "")
        table.append([row["name"]] + [cell(row["cells"].get(mo)) for mo in months])
    for name, p in grid["needs_look"]:
        what = f"expected {'minimum ' if p.minimum else ''}{_fmt(p.expected)}"
        got = (f"paid {_fmt(p.paid)} on {p.paid_date}"
               + (f" ({p.days_late} days late)" if p.status.startswith("late") else "")
               if p.paid_date else "no payment found")
        details.append(f"{name}: due {p.due}, {what}, {got}")
    _table(["item"] + months, table)
    if details:
        print("\nNeeds a look:")
        for d in details:
            print(f"  - {d}")
    if paid_elsewhere:
        print("\n* paid from another account than the item's: " + "; ".join(
            f"{n} from {acct}" for n, acct in sorted(paid_elsewhere)))
    if grid["unmatched"]:
        print(f"\nNot checked (no --pattern): {', '.join(grid['unmatched'])}")
    print("\nok = paid on time and in full; pending = not due yet, or the ledger "
          "doesn't reach it; low/high = amount off; a card bill is low when below "
          "the statement minimum.")


# --------------------------------------------------------------------------
# upcoming: dated payments and running balance per account
# --------------------------------------------------------------------------

@dataclass
class Flow:
    date: date
    item: str
    kind: str
    amount: int
    account_id: int | None         # account whose balance moves (None: not tracked)
    sign: int                      # +1 money in, -1 money out
    source: str
    note: str = ""
    to_account_id: int | None = None
    item_note: str = ""            # the item's own notes (recurring.py add --notes)


def _item_flows(conn, item, start: date, end: date) -> list[tuple[date, int | None, str]]:
    """(date, amount, source) of an item's payments from start to end."""
    if item["kind"] != "card_bill":
        return [(d, item["amount"], "schedule") for d in occurrences(item, start, end)]
    first = due_for(conn, item, start)
    if first.date is None or first.date > end:
        return []
    out = [(first.date, first.amount, first.source)]
    later = {**dict(item), "start_date": (first.date + timedelta(days=1)).isoformat()}
    if first.bill:
        later["due_day"] = date.fromisoformat(first.bill["due_date"]).day
    amount = item["amount"] if item["amount"] is not None else first.amount
    src = "estimated" if first.bill else "schedule"
    out += [(d, amount, src) for d in occurrences(later, start, end)]
    return out


def payment_list(conn, today: date, days: int) -> dict:
    """The plain list of what is scheduled from today to today + days, without
    balances: {"rows": [...], "stopped": [...], "skipped": [...]}.

    flow: 'in', 'out', 'move' (between your own accounts) or 'card' (charged to
    a card, so it is paid again inside that card's bill). Only in and out count
    as money coming in or going out."""
    end = today + timedelta(days=days)
    accounts = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, name, type FROM accounts")}
    out: dict[str, list] = {"rows": [], "stopped": [], "skipped": []}
    for it in _items(conn, "SELECT * FROM recurring_items ORDER BY name"):
        stopped = it.get("stopped_from")
        if stopped or not it["active"]:
            out["stopped"].append({"item": it["name"], "from": stopped})
        if not it["active"]:
            continue
        acct, acct_type = accounts.get(it["account_id"], (None, None))
        to = accounts.get(it["to_account_id"], (None, None))[0]
        if it["kind"] == "income":
            flow = "in"
        elif it["kind"] == "transfer" and to:
            flow = "move"
        elif acct_type == "credit" and it["kind"] != "card_bill":
            flow = "card"
        else:
            flow = "out"
        for d, amount, src in _item_flows(conn, it, today, end):
            out["rows"].append({"date": d.isoformat(), "item": it["name"], "kind": it["kind"],
                                "flow": flow, "amount": amount, "source": src,
                                "account": acct, "to_account": to})
        last = last_date(it)
        out["skipped"] += [{"item": it["name"], "date": d} for d in sorted(it["skips"])
                           if today.isoformat() <= d <= end.isoformat()
                           and not (last and d > last.isoformat())]
    out["rows"].sort(key=lambda r: (r["date"], r["flow"] != "in", r["item"]))
    out["skipped"].sort(key=lambda r: (r["date"], r["item"]))
    return out


def forecast(conn, today: date, days: int) -> tuple[list[Flow], dict, dict]:
    """Every scheduled payment from each account's last imported day to today +
    days, the balances it starts from, and each account's as-of date.

    Payments due between an account's last imported transaction and today are
    included (assumed made), since the balance doesn't reflect them yet. Each
    side of a transfer follows its own account's data: a transfer already in
    the sending account's ledger but not yet in the receiving one's still
    reaches the receiving balance, and the other way round."""
    import generate_snapshot as gs
    balances = gs.account_balances(conn)
    acct_types = dict(conn.execute("SELECT id, type FROM accounts"))
    as_of = {aid: date.fromisoformat(d) for aid, d in conn.execute(
        "SELECT account_id, MAX(date) FROM transactions WHERE account_id IS NOT NULL "
        "GROUP BY account_id")}
    end = today + timedelta(days=days)
    items = _items(conn, "SELECT * FROM recurring_items WHERE active = 1")
    names = dict(conn.execute("SELECT id, name FROM accounts"))

    def is_tracked(a) -> bool:
        return a in balances and acct_types.get(a) != "credit"

    def leg_start(a) -> date:
        """First day an account's balance doesn't already include."""
        return min(as_of[a] + timedelta(days=1), today) if a in as_of else today

    flows: list[Flow] = []
    for it in items:
        acct = it["account_id"]
        tracked = is_tracked(acct)
        to = it["to_account_id"] if it["kind"] == "transfer" else None
        to = to if is_tracked(to) else None
        start = leg_start(acct) if tracked else today
        if to is not None:
            start = min(start, leg_start(to))
        for d, amount, src in _item_flows(conn, it, start, end):
            if amount is None:
                continue
            if to is not None:
                out_leg = acct if tracked and d >= leg_start(acct) else None
                in_leg = to if d >= leg_start(to) else None
                if out_leg is None and in_leg is None:
                    continue
                note = ""
                if out_leg is None:
                    note = (f"already in {names.get(acct)}'s data" if tracked
                            else "from an account not in the ledger")
                flows.append(Flow(d, it["name"], it["kind"], amount, out_leg, -1, src,
                                  note, to_account_id=in_leg))
                continue
            if tracked and d < leg_start(acct):
                continue
            if it["kind"] == "income":
                flows.append(Flow(d, it["name"], it["kind"], amount,
                                  acct if tracked else None, +1, src))
            elif acct_types.get(acct) == "credit" and it["kind"] != "card_bill":
                flows.append(Flow(d, it["name"], it["kind"], amount, None, -1, src,
                                  "on the card; paid with its bill"))
            elif not tracked:
                flows.append(Flow(d, it["name"], it["kind"], amount, None, -1, src,
                                  "account not in the ledger"))
            else:
                flows.append(Flow(d, it["name"], it["kind"], amount, acct, -1, src))
    item_notes = {it["name"]: it["notes"] or "" for it in items}
    for f in flows:
        f.item_note = item_notes.get(f.item, "")
    flows.sort(key=lambda f: (f.date, -f.sign, f.item))
    return flows, balances, as_of


@dataclass
class Step:
    flow: Flow
    balance: int | None            # running balance of `account_id` after the flow
    to_balance: int | None         # running balance of the receiving account


def simulate(flows: list[Flow], balances: dict, as_of: dict, today: date) -> tuple[list[Step], dict]:
    """Walk the flows in order, keeping a running balance per account.

    Returns the steps and, per account the flows touch, {"start", "as_of",
    "in", "out", "end", "lowest", "lowest_date"}. The lowest point starts at
    the opening balance, so an account that only receives money never shows
    a low below where it started."""
    running = dict(balances)
    summary: dict[int, dict] = {}

    def move(acct, delta, d):
        s = summary.get(acct)
        if s is None:
            s = summary[acct] = {"start": balances[acct], "as_of": as_of.get(acct, today),
                                 "in": 0, "out": 0, "lowest": running[acct],
                                 "lowest_date": as_of.get(acct, today)}
        running[acct] += delta
        s["in" if delta > 0 else "out"] += abs(delta)
        s["end"] = running[acct]
        if running[acct] < s["lowest"]:
            s["lowest"], s["lowest_date"] = running[acct], d

    steps = []
    for f in flows:
        bal = to_bal = None
        if f.account_id is not None:
            move(f.account_id, f.sign * f.amount, f.date)
            bal = running[f.account_id]
        if f.to_account_id is not None:
            move(f.to_account_id, f.amount, f.date)
            to_bal = running[f.to_account_id]
        steps.append(Step(f, bal, to_bal))
    return steps, summary


def off_balance(flows: list[Flow]) -> dict[str, int]:
    """Money out that no tracked balance carries, by reason (Flow.note)."""
    off: dict[str, int] = defaultdict(int)
    for f in flows:
        if f.account_id is None and f.to_account_id is None and f.sign < 0:
            off[f.note] += f.amount
    return dict(off)


def upcoming_cmd(conn, a, today: date | None = None) -> None:
    today = today or date.today()
    flows, balances, as_of = forecast(conn, today, a.days)
    names = dict(conn.execute("SELECT id, name FROM accounts"))
    only = _get(conn, "accounts", a.account)[0] if a.account else None
    steps, summary = simulate(flows, balances, as_of, today)
    table = []
    marks = {"schedule": "", "statement": " (stmt)", "estimated": " (est.)"}
    for st in steps:
        f = st.flow
        legs = [x for x in (f.account_id, f.to_account_id) if x is not None]
        if only is not None and only not in legs:
            continue
        if (only is None and f.account_id is not None) or (
                only is not None and f.account_id == only):
            acct, bal = f.account_id, st.balance
        else:
            acct, bal = f.to_account_id, st.to_balance
        when = f"{f.date}{marks[f.source]}" + (" *" if f.date < today else "")
        where = names.get(acct, "-") if acct is not None else "-"
        if f.to_account_id is not None and only is None and f.account_id is not None:
            where += f" -> {names[f.to_account_id]}"
        elif f.account_id is None and f.to_account_id is not None:
            where = f"-> {names[f.to_account_id]}"
        flag = " ".join(x for x in (
            f.note, "BELOW ZERO" if bal is not None and bal < 0 else "") if x)
        table.append((when, f.item, f.kind, where,
                      f"{'+' if f.sign > 0 or (acct is not None and acct == f.to_account_id) else '-'}"
                      f"{f.amount:,}",
                      _fmt(bal) if bal is not None else "-", flag))
    if not table:
        print(f"Nothing scheduled in the next {a.days} days.")
        return
    _table(["date", "item", "kind", "account", "amount", "balance", ""], table, {4, 5})
    print("\n* due after the account's last imported transaction, before today: "
          "assumed paid. (stmt)/(est.): from the card statement / estimated from it.")
    print("\nBy account (balance from the ledger, as of its last imported day):")
    rows = []
    for acct in sorted(summary, key=lambda x: names[x]):
        if only is not None and acct != only:
            continue
        s = summary[acct]
        rows.append((names[acct], s["as_of"], _fmt(s["start"]), _fmt(s["in"]),
                     _fmt(s["out"]), _fmt(s["end"]),
                     f"{_fmt(s['lowest'])} on {s['lowest_date']}"
                     + ("  SHORT" if s["lowest"] < 0 else "")))
    _table(["account", "as of", "start", "in", "out", "end", "lowest"], rows, {2, 3, 4, 5})
    off = off_balance(flows)
    if off and only is None:
        print("\nNot in any balance: " + "; ".join(
            f"{_fmt(v)} {k}" for k, v in sorted(off.items())) + ".")
    print("\nTransfers between your own accounts are only in the forecast if they are "
          "scheduled (--kind transfer --to ACCOUNT).")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = _Parser(description="Track recurring payments and income.")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = p.add_subparsers(dest="action", required=True)

    c = sub.add_parser("detect", help="Suggest recurring payments found in the ledger")
    c.set_defaults(fn=detect_cmd)
    c.add_argument("--since", help="Only look at transactions from this date "
                   "(default: 12 months before the latest one)")
    c.add_argument("--min-months", type=int, default=3)
    c.add_argument("--min-amount", default="50rb", help="Ignore smaller amounts (fees)")
    c.add_argument("--max-spread", type=float, default=4,
                   help="Largest typical distance in days from the due day")
    c.add_argument("--stopped", action="store_true",
                   help="Also show payments that stopped two or more months ago")
    c.add_argument("--all", action="store_true", help="Also show ones already tracked")
    c.add_argument("--transfers", action="store_true",
                   help="Also show transfers that don't pay a card or loan "
                   "(moves between your own accounts)")

    for name, fn in (("add", add_cmd), ("set", set_cmd)):
        c = sub.add_parser(name, help=f"{name.title()} a recurring item")
        c.set_defaults(fn=fn)
        c.add_argument("name")
        c.add_argument("--kind", choices=KINDS)
        c.add_argument("--account", help="Account the money leaves (or lands in); "
                       "for a charge billed to a card, the card")
        c.add_argument("--to", help="Transfer: the account the money lands in")
        c.add_argument("--category", help="Category name or id")
        c.add_argument("--amount", help="Expected amount per payment")
        c.add_argument("--mode", choices=MODES, help="fixed, average (varies: amount is "
                       "a typical value) or statement (card bill: the latest statement's "
                       "minimum payment)")
        c.add_argument("--frequency", choices=FREQUENCIES)
        c.add_argument("--day", type=int, help="Due day of the month (31 = month end)")
        c.add_argument("--day2", type=int, help="Second due day (semimonthly)")
        c.add_argument("--start", help="First payment date (sets the months of a "
                       "quarterly/yearly item)")
        c.add_argument("--end", help="Last payment date")
        c.add_argument("--remaining", type=int, help="Payments left, counting the next "
                       "one due (sets --end)")
        c.add_argument("--debt", help="Debt this pays (setup.py debt list)")
        c.add_argument("--pattern", help="Words in the transaction description that "
                       "identify a payment of this item (numbers, punctuation and case "
                       "are ignored)")
        c.add_argument("--notes")
        if name == "set":
            c.add_argument("--rename")
            g = c.add_mutually_exclusive_group()
            g.add_argument("--active", dest="active", action="store_true", default=None)
            g.add_argument("--inactive", dest="active", action="store_false")

    c = sub.add_parser("stop", help="No more payments of this item, from today or a date")
    c.set_defaults(fn=stop_cmd)
    c.add_argument("name")
    c.add_argument("--from", dest="from_", metavar="DATE",
                   help="First day without payments (default: today)")

    c = sub.add_parser("resume", help="Bring a stopped item back")
    c.set_defaults(fn=resume_cmd)
    c.add_argument("name")
    c.add_argument("--from", dest="from_", metavar="DATE",
                   help="First day with payments again (default: today)")

    c = sub.add_parser("skip", help="Leave out one payment, keep the rest")
    c.set_defaults(fn=skip_cmd)
    c.add_argument("name")
    c.add_argument("--on", metavar="DATE", help="Its due date (default: the next one)")
    c.add_argument("--undo", action="store_true",
                   help="Put a skipped payment back (without --on: all upcoming ones)")

    c = sub.add_parser("remove", help="Delete a recurring item")
    c.set_defaults(fn=remove_cmd)
    c.add_argument("name")

    c = sub.add_parser("check", help="Was each payment made, on time and in full?")
    c.set_defaults(fn=check_cmd)
    c.add_argument("--months", type=int, default=4, help="Months back to check (default 4)")
    c.add_argument("--item", help="Only this item")

    c = sub.add_parser("upcoming", help="Payments due soon, with the running balance "
                       "of each account")
    c.set_defaults(fn=upcoming_cmd)
    c.add_argument("--days", type=int, default=45, help="Days ahead (default 45)")
    c.add_argument("--account", help="Only payments that move this account")

    c = sub.add_parser("list", help="List recurring items with their next due date")
    c.set_defaults(fn=list_cmd)
    c.add_argument("--all", action="store_true", help="Include inactive items")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if not args.db.exists():
        raise SetupError(f"DB not found: {args.db}. Run init_db.py first.")
    conn = connect(args.db)
    try:
        if args.fn is not detect_cmd and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='recurring_items'").fetchone():
            raise SetupError("This DB has no recurring_items table yet: "
                             "run scripts/migrate.py first.")
        args.fn(conn, args)
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise SetupError(f"Database rejected the change: {e}") from e
    finally:
        conn.close()


if __name__ == "__main__":
    main()
