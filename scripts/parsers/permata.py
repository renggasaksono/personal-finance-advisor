"""PermataBank savings-account e-statements ("Rekening Koran / Account Statement").

One PDF covers every savings product of a customer for one month; each product
gets its own section. Only the Permata ME Saver section is parsed (the
everyday account a PermataKPR instalment is debited from); a savings plan such
as 'PMD REGULAR' shows up there as a 'PB KE ... SETORAN BULANAN PPMD' transfer.

Text layout (pdfplumber). A row is 'DD/MM DD/MM <description> <amount>
<balance>' with Indonesian number formatting; the statement does not mark
debits, so the direction comes from the change in the running balance.
Detail lines follow until the next row, and the section ends with
'Total <debits> <credits>':

    Periode Laporan 01 OKTOBER 2030 - 31 OKTOBER 2030
    ...
    Nama Permata ME Saver ...
    SALDO AWAL 1.000.000,00
    16/10 16/10 TRF INCOMING BIFAST DARI BUDI 5.000.000,00 6.000.000,00
    PT BANK CONTOH 04:40:26
    29/10 29/10 Interest LN Pay. 3.000.000,00 3.000.000,00
    Total 3.000.000,00 5.000.000,00

The first page's account summary ('Permata ME Saver IDR 1 <balance>
<balance>') gives the closing balance.

Direction rules for this account, which exists to pay the mortgage:
  - incoming transfers ('TRF [INCOMING BIFAST] DARI', 'PB DARI') are transfers: the money
    was already counted as spending when it left the household's main account
    (or it moves between the customer's own accounts);
  - loan repayments ('... LN Pay.') are transfers: the loan is a `debts` row
    whose balance is kept from the bank, and counting the instalment as
    spending here would count the same money twice;
  - 'PB KE' (to the customer's own savings plan) is a transfer;
  - bank interest is income; tax, fees and anything else follow classify.py.
"""
from __future__ import annotations

import re

from classify import Context, classify_direction, untracked_transfer_sign

NAME = "permata"
STRICT = True   # ingest refuses a statement whose balances do not reconcile
PRODUCT = "Permata ME Saver"

_MONTHS = {"januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5,
           "juni": 6, "juli": 7, "agustus": 8, "september": 9, "oktober": 10,
           "november": 11, "desember": 12}
_AMT = r"\d{1,3}(?:\.\d{3})*,\d{2}"
_PERIOD_RE = re.compile(r"Periode Laporan\s+\d{2}\s+([A-Z]+)\s+(20\d{2})\s+-", re.I)
_ROW_RE = re.compile(rf"^(\d{{2}})/(\d{{2}})\s+\d{{2}}/\d{{2}}\s+(.*?)\s*({_AMT})\s+({_AMT})$")
_OPEN_RE = re.compile(rf"^SALDO AWAL\s+({_AMT})$")
_TOTAL_RE = re.compile(rf"^Total\s+({_AMT})\s+({_AMT})$")
_NAME_RE = re.compile(r"^Nama(?: Produk)?\s+(.*)$")
_SUMMARY_RE = re.compile(rf"^{re.escape(PRODUCT)}\s+IDR\s+\d+\s+({_AMT})\s+{_AMT}$", re.M)
_TIME_RE = re.compile(r"\b\d\s?\d?:\s?\d{2}(?::\d{2})?\b")
_FOOTER = ("/Page ", "PT Bank Permata", "PermataBank.com", "serta merupakan")



def _cents(s: str) -> int:
    whole, frac = s.replace(".", "").split(",")
    return int(whole) * 100 + int(frac)


def _rupiah(cents: int) -> int:
    return (abs(cents) + 50) // 100


def _period(text: str) -> tuple[int, int] | None:
    m = _PERIOD_RE.search(text)
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return int(m.group(2)), _MONTHS[m.group(1).lower()]


def detect(text: str) -> bool:
    return ("PT Bank Permata" in text and "Rekening Koran" in text
            and PRODUCT in text and _period(text) is not None)


def _section(text: str) -> tuple[int | None, list[dict], tuple[int, int] | None]:
    """Opening balance, raw rows and the (debits, credits) footer of the
    PRODUCT section. A section may continue across pages."""
    product, opening, rows, total, cur = None, None, [], None, None
    for raw in text.splitlines():
        line = raw.strip()
        if m := _NAME_RE.match(line):
            product = PRODUCT if m.group(1).startswith(PRODUCT) else m.group(1)
            cur = None
            continue
        if product != PRODUCT or total is not None:
            continue
        if line.startswith(_FOOTER):
            cur = None
            continue
        if m := _OPEN_RE.match(line):
            opening = _cents(m.group(1))
        elif m := _TOTAL_RE.match(line):
            total = (_cents(m.group(1)), _cents(m.group(2)))
            cur = None
        elif m := _ROW_RE.match(line):
            cur = {"day": int(m.group(1)), "month": int(m.group(2)),
                   "head": m.group(3), "amount": _cents(m.group(4)),
                   "balance": _cents(m.group(5)), "cont": []}
            rows.append(cur)
        elif cur is not None and line:
            cur["cont"].append(line)
    return opening, rows, total


def describe(head: str, cont: list[str]) -> str:
    """One-line description; clock times (split across lines) are dropped."""
    text = " ".join([head, *cont])
    text = _TIME_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" :")


def _direction(desc: str, signed: int, ctx: Context | None) -> str:
    if untracked_transfer_sign(desc) == (1 if signed > 0 else -1):
        return "transfer"
    if signed > 0:
        return "income"
    d = classify_direction(desc, "bank", ctx)
    return "expense" if d == "income" else d


def parse(text: str, source_type: str | None = "bank",
          ctx: Context | None = None) -> list[dict]:
    """Rows like parse_statement_local, plus 'signed_cents' (credits
    positive) and 'balance_cents'."""
    period = _period(text)
    if not period:
        return []
    year, month = period
    opening, raw, _total = _section(text)
    prev = opening if opening is not None else 0
    out = []
    for r in raw:
        signed = r["balance"] - prev
        if abs(signed) != r["amount"]:          # balance gap: trust the sign of
            signed = r["amount"] if signed > 0 else -r["amount"]  # the change
        prev = r["balance"]
        desc = describe(r["head"], r["cont"])
        y = year - 1 if r["month"] > month else year
        out.append({
            "date": f"{y:04d}-{r['month']:02d}-{r['day']:02d}",
            "description": desc,
            "amount": _rupiah(signed),
            "direction": _direction(desc, signed, ctx),
            "ambiguous": False,
            "signed_cents": signed,
            "balance_cents": r["balance"],
        })
    return out


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Opening + credits - debits == the summary's closing balance, the
    section's Total line matches the rows, and every running balance follows."""
    rows = parse(text) if rows is None else rows
    opening, raw, total = _section(text)
    m = _SUMMARY_RE.search(text)
    closing = _cents(m.group(1)) if m else None
    credits = sum(r["signed_cents"] for r in rows if r["signed_cents"] > 0)
    debits = -sum(r["signed_cents"] for r in rows if r["signed_cents"] < 0)
    problems = []
    if opening is None:
        problems.append("SALDO AWAL not found")
    if closing is None:
        problems.append(f"{PRODUCT} balance not found in the account summary")
    if opening is not None:
        running = opening
        for r in rows:
            running += r["signed_cents"]
            if running != r["balance_cents"]:
                problems.append(f"{r['date']}: running balance {running / 100:,.2f} "
                                f"!= printed {r['balance_cents'] / 100:,.2f}")
                running = r["balance_cents"]
        if closing is not None and opening + credits - debits != closing:
            problems.append("opening + credits - debits != closing balance")
    if rows and total is None:
        problems.append("section Total line not found")
    elif total is not None and total != (debits, credits):
        problems.append(f"debits/credits {debits / 100:,.2f}/{credits / 100:,.2f} "
                        "!= section Total")
    return {"period": _period(text), "opening": opening, "closing": closing,
            "rows": len(rows), "problems": problems, "ok": not problems}
