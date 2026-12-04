"""GoPay e-statements ("GoPay Transaction History" PDFs from the Gojek app).

Text layout (pdfplumber). Every page repeats the header line; page 1 also
carries the account holder and the month's totals. A row is two lines: date,
description, the first part of the transaction id, payment method and amount,
then the time and the rest of the id:

    E-statement Halaman 1 dari 2 Periode transaksi : 1 Maret 2030 - 31 Maret 2030
    <name>
    Total Coins didapatkan Total Coins dipakai Total pemasukan Total pengeluaran
    <phone>
    22 0 Rp150.000 Rp120.500
    <email>
    Tanggal Transaksi ID transaksi Metode pembayaran Jumlah
    09/03/2030 Warung Contoh 0120300309111111abCD GoPay Saldo -Rp22.000
    11:11 aB12cDID
    09/03/2030 Cashback Warung Contoh 0220300309111122efGH GoPay Coins 22
    11:11 eF34gHID
    09/03/2030 GoPay top up 0520300309100000ijKL GoPay Saldo Rp40.000
    10:00 iJ56kLID

The last row of a page can run into the next page's header line
('10:00 iJ56kLIDE-statement Halaman 2 ...'); that is split off.

Money rows are those with an 'Rp' amount: negative is money out of the
wallet. 'GoPay Coins 18' rows are loyalty coins earned (not money) and are
dropped. A purchase paid partly with coins shows its full price on a 'GoPay
Coins -Rp25.000' row followed by a bare 'GoPay Saldo' line; the coins used
(the header's 'Total Coins dipakai', 1 coin = Rp1) are taken off it so the
row is what left the wallet. With several such rows in a month the coins
can't be split between them and the statement does not reconcile.

Directions: top-ups are transfers (the bank side is the same money); other
money in (GoPay Saldo cashback, money received) is income; money out is
spending unless classify.py says it is an own-account transfer.
"""
from __future__ import annotations

import re

from classify import Context, classify_direction

NAME = "gopay"
STRICT = True   # ingest refuses a statement whose totals do not reconcile

_MONTHS = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5,
           "juni": 6, "juli": 7, "agustus": 8, "september": 9, "oktober": 10,
           "november": 11, "desember": 12}

_PAGE_RE = re.compile(
    r"E-statement\s+Halaman\s+(\d+)\s+dari\s+(\d+)\s+Periode transaksi\s*:\s*"
    r"(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})")
_TOTALS_HEADER = "Total Coins didapatkan Total Coins dipakai Total pemasukan Total pengeluaran"
_TOTALS_RE = re.compile(r"^(\d[\d.]*)\s+(\d[\d.]*)\s+Rp([\d.]+)\s+Rp([\d.]+)\s*$")
_TABLE_HEADER = "Tanggal Transaksi ID transaksi Metode pembayaran Jumlah"
_ROW_RE = re.compile(
    r"^(\d{2})/(\d{2})/(20\d{2})\s+(.*?)\s*\b([A-Z0-9]{1,3}\d{8,}[A-Za-z0-9]*)\s+"
    r"(GoPay \w+|.+?)\s+(-?Rp[\d.]+|\d[\d.]*)\s*$")
_TAIL_RE = re.compile(r"^\d{2}:\d{2}\s+(\S+?)(?:E-statement\b.*)?$")


def _int(s: str) -> int:
    return int(s.replace(".", "") or 0)


def _date(day: str, month: str, year: str) -> str | None:
    mon = _MONTHS.get(month.lower())
    return f"{int(year):04d}-{mon:02d}-{int(day):02d}" if mon else None


def period(text: str) -> tuple[str, str] | None:
    """(first day, last day) of the statement as ISO dates."""
    m = _PAGE_RE.search(text)
    if not m:
        return None
    start, end = _date(*m.group(3, 4, 5)), _date(*m.group(6, 7, 8))
    return (start, end) if start and end else None


def detect(text: str) -> bool:
    return (_TOTALS_HEADER in text and _TABLE_HEADER in text
            and period(text) is not None)


def _raw_rows(text: str) -> list[dict]:
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if m := _ROW_RE.match(line):
            amount = m.group(7)
            rows.append({
                "date": f"{m.group(3)}-{m.group(2)}-{m.group(1)}",
                "description": m.group(4).strip(),
                "ref": m.group(5),
                "method": m.group(6),
                "money": "Rp" in amount,
                "value": (-1 if amount.startswith("-") else 1)
                * _int(amount.replace("-", "").replace("Rp", "")),
                "split": False,
            })
        elif rows and (t := _TAIL_RE.match(line)):
            rows[-1]["ref"] += t.group(1)
        elif rows and line == "GoPay Saldo":   # rest of a coins + saldo payment
            rows[-1]["split"] = True
    return rows


def summary(text: str) -> dict:
    """Header figures: coins earned/used, money in/out (rupiah), pages."""
    out = {"period": period(text), "coins_earned": None, "coins_used": None,
           "money_in": None, "money_out": None, "pages": None, "pages_seen": set()}
    for m in _PAGE_RE.finditer(text):
        out["pages_seen"].add(int(m.group(1)))
        out["pages"] = int(m.group(2))
    for raw in text.splitlines():
        if m := _TOTALS_RE.match(raw.strip()):
            out["coins_earned"], out["coins_used"] = _int(m.group(1)), _int(m.group(2))
            out["money_in"], out["money_out"] = _int(m.group(3)), _int(m.group(4))
            break
    return out


def _classify_line(desc: str) -> str:
    # 'Ditransfer ke <name>': spell out the transfer word classify.py looks for.
    return re.sub(r"^Ditransfer\b", "Transfer", desc)


def parse(text: str, source_type: str | None = "ewallet",
          ctx: Context | None = None) -> list[dict]:
    """Money rows in the shape parse_statement_local returns, plus
    'signed' (money in positive) and 'external_ref' (the GoPay id)."""
    s = summary(text)
    raw = [r for r in _raw_rows(text) if r["money"]]
    split = [r for r in raw if r["split"] or r["method"] == "GoPay Coins"]
    if len(split) == 1 and s["coins_used"]:
        split[0]["value"] += s["coins_used"]        # value is negative
    out = []
    for r in raw:
        if r["value"] == 0:
            continue
        line = _classify_line(r["description"])
        kind = classify_direction(line, "ewallet", ctx)
        if kind != "transfer":
            kind = "income" if r["value"] > 0 else "expense"
        out.append({
            "date": r["date"],
            "description": r["description"],
            "amount": abs(r["value"]),
            "direction": kind,
            "ambiguous": False,
            "signed": r["value"],
            "external_ref": r["ref"],
        })
    return out


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Rows add up to the header's money in / money out, coins earned match
    the coin rows, and every page of the statement is present."""
    rows = parse(text) if rows is None else rows
    s = summary(text)
    problems = []
    if s["money_in"] is None:
        problems.append("header totals (Total pemasukan / pengeluaran) not found")
    else:
        money_in = sum(r["signed"] for r in rows if r["signed"] > 0)
        money_out = -sum(r["signed"] for r in rows if r["signed"] < 0)
        if money_in != s["money_in"]:
            problems.append(f"money in {money_in:,} != header {s['money_in']:,}")
        if money_out != s["money_out"]:
            problems.append(f"money out {money_out:,} != header {s['money_out']:,}")
        coins = sum(r["value"] for r in _raw_rows(text) if not r["money"])
        if coins != s["coins_earned"]:
            problems.append(f"coins earned {coins:,} != header {s['coins_earned']:,}")
        splits = sum(1 for r in _raw_rows(text)
                     if r["money"] and (r["split"] or r["method"] == "GoPay Coins"))
        if s["coins_used"] and splits != 1:
            problems.append(f"{s['coins_used']:,} coins used across {splits} "
                            "payments: can't tell which")
    if s["pages"] and s["pages_seen"] != set(range(1, s["pages"] + 1)):
        problems.append(f"pages {sorted(s['pages_seen'])} of {s['pages']}")
    return {**{k: v for k, v in s.items() if k != "pages_seen"},
            "rows": len(rows), "problems": problems, "ok": not problems}
