"""BCA Tahapan savings-account e-statements ("REKENING TAHAPAN" PDFs).

Text layout (pdfplumber). A row starts with DD/MM; the amount is followed by
'DB' for a debit (credits carry no marker) and, on the day's last row, the
running balance. Detail lines follow until the next row:

    REKENING TAHAPAN
    ...                                   PERIODE : OKTOBER 2026
    TANGGAL KETERANGAN CBG MUTASI SALDO
    01/10 SALDO AWAL 1,000,000.00
    01/10 TRSF E-BANKING DB 0110/FTFVA/WS00001 50,000.00 DB
    TANGGAL :30/09
    12208/SHOPEEPAY
    -
    100000001
    01/10 KR OTOMATIS NTRF@1000000001 13,500,000.00 14,450,000.00
    @BCA00000000001
    Bersambung ke halaman berikut         <- page break: header repeats
    ...
    SALDO AWAL : 1,000,000.00
    MUTASI CR : 13,500,000.00 1
    MUTASI DB : 50,000.00 1
    SALDO AKHIR : 14,450,000.00

Descriptions are rebuilt in the shape the BCA CSV export gives them
('TRSF E-BANKING DB / 0110/FTFVA/WS00001 / 12208/SHOPEEPAY / 100000001',
'TRANSAKSI DEBIT / TGL: 0930 QR 914 00000.00SHOP NAME'), so classify.py and
the merchant map treat PDF and CSV rows alike. Amounts keep their cents for
reconciliation ('signed_cents'); 'amount' is rounded like the CSV import.
"""
from __future__ import annotations

import re

from classify import Context, classify_direction

NAME = "bca-tahapan"
STRICT = True   # ingest refuses a statement whose balances do not reconcile

_MONTHS = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5,
           "juni": 6, "juli": 7, "agustus": 8, "september": 9, "oktober": 10,
           "november": 11, "desember": 12}

_AMT = r"\d{1,3}(?:,\d{3})*\.\d{2}"
_ROW_RE = re.compile(
    rf"^(\d{{2}})/(\d{{2}})\s+(.*?)\s+({_AMT})(?:\s+(DB))?(?:\s+({_AMT}))?\s*$")
_PERIOD_RE = re.compile(r"PERIODE\s*:\s*([A-Z]+)\s+(20\d{2})", re.I)
_TABLE_HEADER = "TANGGAL KETERANGAN CBG MUTASI SALDO"
_PAGE_BREAK = "Bersambung ke halaman berikut"
_FOOT = {
    "opening": re.compile(rf"^SALDO AWAL\s*:\s*({_AMT})\s*$"),
    "credits": re.compile(rf"^MUTASI CR\s*:\s*({_AMT})\s+(\d+)\s*$"),
    "debits": re.compile(rf"^MUTASI DB\s*:\s*({_AMT})\s+(\d+)\s*$"),
    "closing": re.compile(rf"^SALDO AKHIR\s*:\s*({_AMT})\s*$"),
}
_POSTED_DATE_RE = re.compile(r"^TANGGAL\s*:\s*\d{2}/\d{2}\s*")
_CBG_RE = re.compile(r"\s+\d{4}$")         # branch code before the amount

# Transaction-type prefixes and how the CSV export lays out what follows.
#   lines   each PDF line is its own ' / ' part
#   spaced  the detail is one line, words joined by spaces
#   cont    only the continuation lines, joined by spaces
#   first   only the rest of the first line
_TYPES = (
    ("TRSF E-BANKING DB", "lines"), ("TRSF E-BANKING CR", "lines"),
    ("TRANSAKSI DEBIT", "spaced"), ("BI-FAST DB", "spaced"),
    ("BI-FAST CR", "spaced"), ("KR OTOMATIS", "spaced"),
    ("DB OTOMATIS", "spaced"), ("SWITCHING CR", "spaced"),
    ("SWITCHING DB", "spaced"), ("KARTU KREDIT/PL", "cont"),
    ("KARTU DEBIT", "first"), ("FLAZZ BCA", "spaced"),
    ("TARIKAN ATM", "first"), ("BYR VIA E-BANKING", "lines"),
)


def _cents(s: str) -> int:
    whole, frac = s.replace(",", "").split(".")
    return int(whole) * 100 + int(frac)


def _rupiah(cents: int) -> int:
    """Whole rupiah, rounded half up (as ingest_sheet.parse_amount does)."""
    return (abs(cents) + 50) // 100


def _period(text: str) -> tuple[int, int] | None:
    m = _PERIOD_RE.search(text)
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return int(m.group(2)), _MONTHS[m.group(1).lower()]


def detect(text: str) -> bool:
    return ("REKENING TAHAPAN" in text and _TABLE_HEADER in text
            and _period(text) is not None)


def _body_lines(text: str):
    """Table lines only: page headers and the footer summary are skipped."""
    in_table = False
    for raw in text.splitlines():
        line = raw.strip()
        if line == _TABLE_HEADER:
            in_table = True
            continue
        if line.startswith(_PAGE_BREAK):
            in_table = False
            continue
        if line.startswith("SALDO AWAL :"):
            return
        if in_table and line:
            yield line


def describe(head: str, cont: list[str]) -> str:
    """CSV-style description from the first-line text and detail lines."""
    head = _CBG_RE.sub("", head.strip())
    cont = [c for c in (_POSTED_DATE_RE.sub("", c).strip() for c in cont)
            if c and c != "-"]
    for prefix, mode in _TYPES:
        if not head.startswith(prefix):
            continue
        detail = head[len(prefix):].strip()
        if prefix == "TRANSAKSI DEBIT":         # 'TGL: 30/09' -> 'TGL: 0930'
            detail = re.sub(r"TGL:\s*(\d{2})/(\d{2})", r"TGL: \2\1", detail)
            cont = [re.sub(r"^(QRC?)(\d)", r"\1 \2", c) for c in cont]  # QRC014
        if prefix.startswith("BI-FAST"):
            detail = re.sub(r"^BIF\s+", "", detail)
        if prefix == "TARIKAN ATM":
            detail = f"TARIKAN ATM {detail}".strip()
        if mode == "lines":
            parts = [detail, *cont]
        elif mode == "spaced":
            parts = [" ".join(p for p in (detail, *cont) if p)]
        elif mode == "cont":
            parts = [" ".join(cont)]
        else:
            parts = [detail]
        return " / ".join(p for p in (prefix, *parts) if p)
    return " / ".join([head, *cont])


def _raw_rows(text: str) -> list[dict]:
    rows, cur = [], None
    for line in _body_lines(text):
        m = _ROW_RE.match(line)
        if m:
            cur = {"day": int(m.group(1)), "month": int(m.group(2)),
                   "head": m.group(3), "amount": m.group(4),
                   "debit": bool(m.group(5)), "balance": m.group(6),
                   "cont": []}
            rows.append(cur)
        elif cur is not None:
            cur["cont"].append(line)
    return rows


def parse(text: str, source_type: str | None = "bank",
          ctx: Context | None = None) -> list[dict]:
    """Transaction rows in the shape parse_statement_local returns, plus
    'signed_cents' (credits positive) and 'balance_cents' when printed.
    The SALDO AWAL row is the opening balance, not a transaction."""
    period = _period(text)
    if not period:
        return []
    year, month = period
    out = []
    for r in _raw_rows(text):
        if r["head"].strip() == "SALDO AWAL":
            continue
        desc = describe(r["head"], r["cont"])
        cents = _cents(r["amount"])
        direction = "expense" if r["debit"] else "income"
        if classify_direction(desc, "bank", ctx) == "transfer":
            direction = "transfer"
        y = year - 1 if r["month"] > month else year
        out.append({
            "date": f"{y:04d}-{r['month']:02d}-{r['day']:02d}",
            "description": desc,
            "amount": _rupiah(cents),
            "direction": direction,
            "ambiguous": False,
            "signed_cents": -cents if r["debit"] else cents,
            "balance_cents": _cents(r["balance"]) if r["balance"] else None,
        })
    return out


def summary(text: str) -> dict:
    """Footer figures in cents: opening, credits (+count), debits (+count),
    closing; plus 'period' as (year, month)."""
    out = {"period": _period(text), "opening": None, "closing": None,
           "credits": None, "credit_count": None,
           "debits": None, "debit_count": None}
    for raw in text.splitlines():
        line = raw.strip()
        for key, rx in _FOOT.items():
            if m := rx.match(line):
                out[key] = _cents(m.group(1))
                if key in ("credits", "debits"):
                    out[key[:-1] + "_count"] = int(m.group(2))
    return out


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Opening + credits - debits == closing, the footer's totals and counts
    match the rows, and every printed running balance matches."""
    rows = parse(text) if rows is None else rows
    s = summary(text)
    credits = [r["signed_cents"] for r in rows if r["signed_cents"] > 0]
    debits = [-r["signed_cents"] for r in rows if r["signed_cents"] < 0]
    problems = []
    if None in (s["opening"], s["closing"]):
        problems.append("footer SALDO AWAL / SALDO AKHIR not found")
    else:
        running = s["opening"]
        for r in rows:
            running += r["signed_cents"]
            if r["balance_cents"] is not None and r["balance_cents"] != running:
                problems.append(f"{r['date']}: running balance {running / 100:,.2f} "
                                f"!= printed {r['balance_cents'] / 100:,.2f}")
                running = r["balance_cents"]
        if s["opening"] + sum(credits) - sum(debits) != s["closing"]:
            problems.append("opening + credits - debits != closing")
    if (s["credits"], s["credit_count"]) != (sum(credits), len(credits)):
        problems.append(f"credits {sum(credits) / 100:,.2f} x{len(credits)} != "
                        f"footer MUTASI CR")
    if (s["debits"], s["debit_count"]) != (sum(debits), len(debits)):
        problems.append(f"debits {sum(debits) / 100:,.2f} x{len(debits)} != "
                        f"footer MUTASI DB")
    return {**s, "rows": len(rows), "problems": problems, "ok": not problems}
