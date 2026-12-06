"""Jenius (Bank SMBC Indonesia) credit-card billing statements
(Jenius_CreditCardBillingStatement_MM_YYYY_*.pdf).

Text layout (pdfplumber). Page 1 holds the summary:

    BILLING STATEMENT NOVEMBER 2026
    Rp. 2,345,678.90 20 November 2026          <- total due, statement date
    Lancar Rp. 117,284.00 08 Desember 2026     <- minimum payment, due date
    Tagihan Sebelumnya 3,000,000.00            <- previous balance
    Tagihan Saat Ini 845,678.90                <- new charges
    Pembayaran Sebelumnya + 1,500,000.00 CR    <- payments/credits
    Total Tagihan Rp. 2,345,678.90

then one transaction per line, both dates with a 4-digit year and Indonesian
month abbreviations, amounts with English separators and two decimals:

    05 Nov 2026 06 Nov 2026 TOKO MAJU JAYA JAKARTA ID 150,000.00
    01 Nov 2026 01 Nov 2026 Pembayaran Kartu Kredit 1,500,000.00CR

Two layouts exist. Up to mid-2026 the charges sit under the card section and
end with 'Subtotal Rp. ...'; a 'Split Pay (Cicilan)' block then lists each
installment plan ('.../bulan' lines, informational only: the month's
installment is already a charge row), and the bill payment sits under a
'Pembayaran Tagihan' heading WITHOUT a CR flag. Later statements flag the
payment with 'CR' and end with 'Total Rp. ...'.

A foreign-currency charge ends its merchant with the original amount, which
is dropped so the merchant name is stable; in the older layout the merchant
sits on the line above the dated row, which then carries no description:

    CONTOH SOFTWARE USCA (USD 10.00)
    27 Des 2025 29 Des 2025 160,000.00
    (USD 1 = IDR 16,000.00)

Direction: a charge is always spending, even a fee line. A credit paying the
bill ('Pembayaran Kartu Kredit') is a transfer; any other credit (refund,
cashback, reversal) is income-side, as for other card statements. That
includes 'NEW RETAIL PAYMENT PLAN ...CR': the credit that takes a purchase off
the bill when it is converted to installments. It mentions PAYMENT but is not
money from a bank account, so it must not become a transfer.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from classify import Context, classify_direction

NAME = "jenius-cc"

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "mei": 5, "may": 5,
           "jun": 6, "jul": 7, "agt": 8, "agu": 8, "aug": 8, "sep": 9,
           "okt": 10, "oct": 10, "nov": 11, "des": 12, "dec": 12}
_LONG_MONTHS = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5,
                "juni": 6, "juli": 7, "agustus": 8, "september": 9,
                "oktober": 10, "november": 11, "desember": 12}

_DATE = r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})"
_AMOUNT = r"(-?\d{1,3}(?:,\d{3})*\.\d{2})"
_ROW_RE = re.compile(rf"^{_DATE}\s+{_DATE}\s*(.*?)\s*{_AMOUNT}\s*(CR)?$")
_LONG_DATE = r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})"
_TOTAL_DATE_RE = re.compile(rf"Rp\.\s*{_AMOUNT}\s+{_LONG_DATE}$")
_MIN_DUE_RE = re.compile(rf"Rp\.\s*{_AMOUNT}\s+{_LONG_DATE}$")
_PREV_RE = re.compile(rf"^Tagihan Sebelumnya\s+{_AMOUNT}$", re.I)
_NEW_RE = re.compile(rf"^Tagihan Saat Ini\s*\+?\s*{_AMOUNT}\s*(CR)?$", re.I)
_PAID_RE = re.compile(rf"^Pembayaran Sebelumnya\s*\+?\s*{_AMOUNT}\s*(CR)?$", re.I)
_TOTAL_RE = re.compile(rf"^Total Tagihan\s+Rp\.\s*{_AMOUNT}$", re.I)
_FX_TAIL_RE = re.compile(r"\s*\([A-Z]{3}\s+-?[\d,.]+\)\s*$")
_PAYMENT_HEADING = "pembayaran tagihan"
_BILL_PAYMENT_RE = re.compile(r"^pembayaran\s+kartu\s+kredit\b", re.I)
_PAYMENT_PLAN_RE = re.compile(r"\bpayment\s+plan\b", re.I)


def _iso(day: str, mon: str, year: str, months=_MONTHS) -> str | None:
    m = months.get(mon.lower())
    if not m:
        return None
    try:
        return date(int(year), m, int(day)).isoformat()
    except ValueError:
        return None


def _cents(s: str) -> int:
    """'1,234.56' -> 123456."""
    return int(Decimal(s.replace(",", "")) * 100)


def _rupiah(cents: int) -> int:
    return int((Decimal(abs(cents)) / 100).quantize(Decimal(1), ROUND_HALF_UP))


def _lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines()]


def detect(text: str) -> bool:
    return (bool(re.search(r"jenius", text, re.I))
            and "BILLING STATEMENT" in text
            and "Tagihan Sebelumnya" in text)


def parse(text: str, source_type: str | None = "cc",
          ctx: Context | None = None) -> list[dict]:
    """Transaction rows in the shape parse_statement_local returns.

    Each row also carries 'cents' (signed: charges positive, credits negative)
    so totals can be reconciled before amounts are rounded to whole rupiah.
    Zero-amount lines are dropped.
    """
    rows = []
    lines = _lines(text)
    in_payments = False
    for i, line in enumerate(lines):
        low = line.lower()
        if low == _PAYMENT_HEADING:
            in_payments = True
            continue
        if low.startswith("billing statement") or low == "split pay (cicilan)":
            in_payments = False
            continue
        m = _ROW_RE.match(line)
        if not m:
            continue
        d = _iso(*m.group(1, 2, 3))
        if not d:
            continue
        desc = re.sub(r"\s{2,}", " ", m.group(7)).strip()
        if not desc and i:                        # merchant on the line above
            desc = lines[i - 1]
        desc = _FX_TAIL_RE.sub("", desc).strip()  # '(USD 15.00)': one merchant name
        cents = _cents(m.group(8))
        if cents == 0:
            continue
        credit = (bool(m.group(9)) or cents < 0 or in_payments
                  or bool(_BILL_PAYMENT_RE.match(desc)))
        if not credit:
            direction = "expense"
        elif _PAYMENT_PLAN_RE.search(desc):
            direction = "income"                  # installment conversion
        else:
            direction = classify_direction(f"{desc} CR", "cc", ctx)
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
    """Page-1 figures: statement/due date and, in cents, previous balance,
    new charges, payments/credits, total due and minimum payment."""
    out = {"statement_date": None, "due_date": None, "previous_balance": None,
           "new_charges": None, "payments": None, "total_balance": None,
           "minimum_payment": None}
    for line in _lines(text):
        if out["statement_date"] is None and (m := _TOTAL_DATE_RE.search(line)):
            out["statement_date"] = _iso(*m.group(2, 3, 4), months=_LONG_MONTHS)
        elif (out["due_date"] is None and out["statement_date"]
              and (m := _MIN_DUE_RE.search(line))):
            out["minimum_payment"] = _cents(m.group(1))
            out["due_date"] = _iso(*m.group(2, 3, 4), months=_LONG_MONTHS)
        elif out["previous_balance"] is None and (m := _PREV_RE.match(line)):
            out["previous_balance"] = _cents(m.group(1))
        elif out["new_charges"] is None and (m := _NEW_RE.match(line)):
            out["new_charges"] = -_cents(m.group(1)) if m.group(2) else _cents(m.group(1))
        elif out["payments"] is None and (m := _PAID_RE.match(line)):
            out["payments"] = _cents(m.group(1))
        elif out["total_balance"] is None and (m := _TOTAL_RE.match(line)):
            out["total_balance"] = _cents(m.group(1))
    return out


def bill(text: str) -> dict:
    """Statement/due date, balance due and minimum payment, in rupiah."""
    from . import cents_to_rupiah
    s = summary(text)
    return {"statement_date": s["statement_date"], "due_date": s["due_date"],
            "balance_due": cents_to_rupiah(s["total_balance"]),
            "minimum_payment": cents_to_rupiah(s["minimum_payment"])}


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Check previous balance + charges - credits == total due, and the
    summary's split: 'Pembayaran Sebelumnya' is the bill payments (transfers),
    'Tagihan Saat Ini' is charges net of every other credit (refunds,
    installment conversions)."""
    rows = parse(text) if rows is None else rows
    s = summary(text)
    charges = sum(r["cents"] for r in rows if r["cents"] > 0)
    credits = -sum(r["cents"] for r in rows if r["cents"] < 0)
    expected = (s["previous_balance"] or 0) + charges - credits
    paid = -sum(r["cents"] for r in rows
                if r["cents"] < 0 and r["direction"] == "transfer")
    ok = (expected == s["total_balance"]
          and s["new_charges"] in (None, charges - (credits - paid))
          and s["payments"] in (None, paid))
    return {**s, "charges": charges, "credits": credits,
            "expected_balance": expected, "ok": ok}
