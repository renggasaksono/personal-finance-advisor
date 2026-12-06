"""BCA credit-card statements ("REKENING KARTU KREDIT" PDFs).

Text layout (pdfplumber), one transaction per line:

    REKENING KARTU KREDIT
    BUDI SANTOSO ... TANGGAL REKENING : 03 NOVEMBER 2026
    TANGGAL JATUH TEMPO : 19 NOVEMBER 2026
    TAGIHAN BARU : RP 2.345.678                 <- new balance
    PEMBAYARAN MINIMUM : RP 117.284
    SALDO SEBELUMNYA 3.000.000                  <- previous balance
    4111-11XX-XXXX-1111 BUDI SANTOSO            <- card section header
    11-OKT 12-OKT TOKO MAJU JAYA JAKARTA ID 150.000
    SUBTOTAL TRANSAKSI 150.000
    03-NOV 03-NOV BIAYA BUNGA 45.678
    16-OKT 16-OKT PEMBAYARAN - MBCA 1.000.000 CR
    SUBTOTAL 2.345.678

Rows carry day + Indonesian month only (transaction date, posting date); the
year comes from TANGGAL REKENING, stepping back a year for a month after the
statement month (a December charge on a January statement). Amounts are whole
rupiah with '.' thousands separators; credits end in 'CR'.

The strict row pattern is the point: the generic parser also picks up promo
footers such as 'BCA, SD 30 DES 2026. INFO 1500888' as transactions.

Direction: a charge (no CR) is always spending, even a fee line. A CR line
paying the bill ('PEMBAYARAN - MBCA') is a transfer; any other credit
(refund, cashback, reversal) is income-side, as for other card statements.
"""
from __future__ import annotations

import re

from classify import Context, classify_direction

NAME = "bca-cc"

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "mei": 5, "may": 5,
           "jun": 6, "jul": 7, "agu": 8, "agt": 8, "aug": 8, "sep": 9,
           "okt": 10, "oct": 10, "nov": 11, "des": 12, "dec": 12}

_DM = r"(\d{2})-([A-Za-z]{3})"
_AMOUNT = r"(\d{1,3}(?:\.\d{3})*)"
_ROW_RE = re.compile(rf"^{_DM}\s+{_DM}\s+(.*?)\s+{_AMOUNT}(?:\s+(CR))?\s*$")
_FULL_DATE = r"(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})"
_STATEMENT_DATE_RE = re.compile(rf"TANGGAL REKENING\s*:\s*{_FULL_DATE}", re.I)
_DUE_DATE_RE = re.compile(rf"TANGGAL JATUH TEMPO\s*:\s*{_FULL_DATE}", re.I)
_NEW_BALANCE_RE = re.compile(rf"TAGIHAN BARU\s*:\s*RP\s*{_AMOUNT}(?:\s+(CR))?", re.I)
_MINIMUM_RE = re.compile(rf"PEMBAYARAN MINIMUM\s*:\s*RP\s*{_AMOUNT}", re.I)
_PREV_RE = re.compile(rf"^\s*SALDO SEBELUMNYA\s+{_AMOUNT}(?:\s+(CR))?\s*$", re.I)


def _int(s: str, cr: str | None = None) -> int:
    v = int(s.replace(".", ""))
    return -v if cr else v


def _full_date(m: re.Match | None) -> str | None:
    if not m:
        return None
    mon = _MONTHS.get(m.group(2)[:3].lower())
    if not mon:
        return None
    return f"{int(m.group(3)):04d}-{mon:02d}-{int(m.group(1)):02d}"


def detect(text: str) -> bool:
    return ("REKENING KARTU KREDIT" in text
            and bool(_STATEMENT_DATE_RE.search(text))
            and "BCA" in text
            and any(_ROW_RE.match(l.strip()) for l in text.splitlines()))


def parse(text: str, source_type: str | None = "cc",
          ctx: Context | None = None) -> list[dict]:
    """Transaction rows in the shape parse_statement_local returns.

    Each row also carries 'signed' (charges positive, credits negative) so the
    totals can be reconciled. Zero-amount lines are dropped.
    """
    stmt = _full_date(_STATEMENT_DATE_RE.search(text))
    if not stmt:
        return []
    s_year, s_month = int(stmt[:4]), int(stmt[5:7])
    rows = []
    for raw in text.splitlines():
        m = _ROW_RE.match(raw.strip())
        if not m:
            continue
        mon = _MONTHS.get(m.group(2).lower())
        day = int(m.group(1))
        if not mon or not 1 <= day <= 31:
            continue
        year = s_year - 1 if mon > s_month else s_year
        amount = _int(m.group(6))
        if amount == 0:
            continue
        desc = re.sub(r"\s{2,}", " ", m.group(5)).strip()
        credit = bool(m.group(7))
        direction = (classify_direction(f"{desc} CR", "cc", ctx)
                     if credit else "expense")
        rows.append({
            "date": f"{year:04d}-{mon:02d}-{day:02d}",
            "description": desc or None,
            "amount": amount,
            "direction": direction,
            "ambiguous": False,
            "signed": -amount if credit else amount,
        })
    return rows


def summary(text: str) -> dict:
    """Header figures: statement/due date, previous balance, new balance and
    minimum payment (whole rupiah; a CR balance is negative)."""
    out = {"statement_date": _full_date(_STATEMENT_DATE_RE.search(text)),
           "due_date": _full_date(_DUE_DATE_RE.search(text)),
           "previous_balance": None, "new_balance": None,
           "minimum_payment": None}
    if m := _NEW_BALANCE_RE.search(text):
        out["new_balance"] = _int(m.group(1), m.group(2))
    if m := _MINIMUM_RE.search(text):
        out["minimum_payment"] = _int(m.group(1))
    for line in text.splitlines():
        if m := _PREV_RE.match(line.strip()):
            out["previous_balance"] = _int(m.group(1), m.group(2))
            break
    return out


def bill(text: str) -> dict:
    """Statement/due date, balance due and minimum payment, in rupiah."""
    s = summary(text)
    return {"statement_date": s["statement_date"], "due_date": s["due_date"],
            "balance_due": s["new_balance"], "minimum_payment": s["minimum_payment"]}


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Check previous balance + charges - credits == new balance."""
    rows = parse(text) if rows is None else rows
    s = summary(text)
    charges = sum(r["signed"] for r in rows if r["signed"] > 0)
    credits = -sum(r["signed"] for r in rows if r["signed"] < 0)
    expected = (s["previous_balance"] or 0) + charges - credits
    ok = (s["previous_balance"] is not None and s["new_balance"] is not None
          and expected == s["new_balance"])
    return {**s, "charges": charges, "credits": credits,
            "expected_balance": expected, "ok": ok}
