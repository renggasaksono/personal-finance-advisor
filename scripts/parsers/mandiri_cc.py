"""Bank Mandiri credit-card e-billing statements (CC_ebilling_*.pdf).

Text layout (pdfplumber), one transaction per line:

    Transaction Date Posting Date Description Amount (IDR)
    BUDI SANTOSO 4111 11** **** 1111           <- card section header
    Tagihan Bulan Lalu 3,250,000.00            <- previous balance
    05-Oct-26 06-Oct-26 TOKO MAJU JAYA 150,000.00
    20-Oct-26 20-Oct-26 PAYMENT LIVIN - THANK YOU 3,250,000.00 CR
    SUB-TOTAL 1,234,567.89                     <- new balance for the card

Dates carry their own 2-digit year, amounts use English separators with two
decimals, and credits are flagged with a trailing 'CR'. The page header holds
the statement and due dates on a line of their own, and a row with
'Total Balance (IDR)' and 'Minimum Payment (IDR)' for each card.

Direction: a charge (no CR) is always spending, even when it says
'LATE PAYMENT FEE'. A CR line paying the bill is a transfer; any other credit
(refund, cashback, reversal) is income-side, as for other card statements.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from classify import Context, classify_direction

NAME = "mandiri-cc"

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_MONTHS.update({"mei": 5, "agu": 8, "agt": 8, "okt": 10, "des": 12})

_DATE = r"(\d{2})-([A-Za-z]{3})-(\d{2})"
_AMOUNT = r"(-?\d{1,3}(?:,\d{3})*\.\d{2})"
_ROW_RE = re.compile(rf"^{_DATE}\s+{_DATE}\s+(.*?)\s+{_AMOUNT}(?:\s+(CR))?\s*$")
_DATE_PAIR_RE = re.compile(rf"^\s*{_DATE}\s+{_DATE}\s*$")
_PREV_RE = re.compile(rf"^\s*Tagihan Bulan Lalu\s+{_AMOUNT}(?:\s+(CR))?\s*$", re.I)
_SUBTOTAL_RE = re.compile(rf"^\s*SUB-TOTAL\s+{_AMOUNT}(?:\s+(CR))?\s*$", re.I)
# Card summary row under 'Minimum Payment (IDR)':
#   Basic 4111 11** **** 1111 MANDIRI GOLD 1,234,567.89 123,456.78
_CARD_SUMMARY_RE = re.compile(rf"\*{{2,}}.*?\s{_AMOUNT}\s+{_AMOUNT}\s*$")


def _iso(day: str, mon: str, yy: str) -> str | None:
    m = _MONTHS.get(mon.lower())
    if not m:
        return None
    try:
        return date(2000 + int(yy), m, int(day)).isoformat()
    except ValueError:
        return None


def _cents(s: str, cr: str | None = None) -> int:
    """'1,234.56' -> 123456 (signed: a CR balance is negative)."""
    v = int(Decimal(s.replace(",", "")) * 100)
    return -v if cr else v


def _rupiah(cents: int) -> int:
    return int((Decimal(abs(cents)) / 100).quantize(Decimal(1), ROUND_HALF_UP))


def detect(text: str) -> bool:
    return (bool(re.search(r"mandiri", text, re.I))
            and "Tagihan Bulan Lalu" in text
            and any(_ROW_RE.match(l.strip()) for l in text.splitlines()))


def parse(text: str, source_type: str | None = "cc",
          ctx: Context | None = None) -> list[dict]:
    """Transaction rows in the shape parse_statement_local returns.

    Each row also carries 'cents' (signed: charges positive, credits negative)
    so totals can be reconciled before amounts are rounded to whole rupiah.
    Zero-amount lines are dropped.
    """
    rows = []
    for raw in text.splitlines():
        m = _ROW_RE.match(raw.strip())
        if not m:
            continue
        d = _iso(*m.group(1, 2, 3))
        if not d:
            continue
        desc = re.sub(r"\s{2,}", " ", m.group(7)).strip()
        cents = _cents(m.group(8))
        credit = bool(m.group(9)) or cents < 0
        if cents == 0:
            continue
        direction = (classify_direction(f"{desc} CR", "cc", ctx)
                     if credit else "expense")
        rows.append({
            "date": d,
            "description": desc or None,
            "amount": _rupiah(cents),
            "direction": direction,
            "ambiguous": False,
            "cents": -abs(cents) if credit else abs(cents),
        })
    return rows


def summary(text: str) -> dict:
    """Header figures: statement/due date, previous balance, new balance
    (sum of SUB-TOTALs), total balance and minimum payment, all in cents."""
    out = {"statement_date": None, "due_date": None, "previous_balance": 0,
           "subtotal": 0, "total_balance": None, "minimum_payment": None}
    lines = [l.strip() for l in text.splitlines()]
    for i, line in enumerate(lines):
        if out["statement_date"] is None and (m := _DATE_PAIR_RE.match(line)):
            out["statement_date"] = _iso(*m.group(1, 2, 3))
            out["due_date"] = _iso(*m.group(4, 5, 6))
        elif m := _PREV_RE.match(line):
            out["previous_balance"] += _cents(m.group(1), m.group(2))
        elif m := _SUBTOTAL_RE.match(line):
            out["subtotal"] += _cents(m.group(1), m.group(2))
        elif (i and "Minimum Payment" in lines[i - 1]
              and (m := _CARD_SUMMARY_RE.search(line))):
            out["total_balance"] = (out["total_balance"] or 0) + _cents(m.group(1))
            out["minimum_payment"] = (out["minimum_payment"] or 0) + _cents(m.group(2))
    return out


def bill(text: str) -> dict:
    """Statement/due date, balance due and minimum payment, in rupiah."""
    from . import cents_to_rupiah
    s = summary(text)
    return {"statement_date": s["statement_date"], "due_date": s["due_date"],
            "balance_due": cents_to_rupiah(s["total_balance"] if s["total_balance"]
                                           is not None else s["subtotal"]),
            "minimum_payment": cents_to_rupiah(s["minimum_payment"])}


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Check previous balance + charges - credits == SUB-TOTAL == total due."""
    rows = parse(text) if rows is None else rows
    s = summary(text)
    charges = sum(r["cents"] for r in rows if r["cents"] > 0)
    credits = -sum(r["cents"] for r in rows if r["cents"] < 0)
    expected = s["previous_balance"] + charges - credits
    ok = expected == s["subtotal"] and (
        s["total_balance"] is None or s["total_balance"] == s["subtotal"])
    return {**s, "charges": charges, "credits": credits,
            "expected_balance": expected, "ok": ok}
