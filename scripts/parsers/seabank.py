"""SeaBank savings-account e-statements ("BANK STATEMENT", English layout).

One PDF covers one calendar month. The account summary gives the opening
balance, total outgoing, total incoming and the closing balance:

    ACCOUNT SUMMARY
    01 MAR 2030 to 31 MAR 2030
    ACCOUNT STARTING BALANCE (IDR) TOTAL OUTGOING (IDR) TOTAL INCOMING (IDR) ENDING BALANCE (IDR)
    SAVINGS 1.000.000 300.000 5.000.000 5.700.000

Text layout (pdfplumber). A transaction is a block of lines: the counterparty
(sometimes split around the date line), a date line 'DD MON [more name]
<amount> <balance>' and a closing line naming the kind of transaction
('Transfer', 'Payment', 'Top Up - eWallet', 'Interest', 'Tax',
'Loan Repayment', 'Adjustment'):

    BUDI SANTOSO
    02 MAR BANK CONTOH 1234567890 250.000 750.000
    Transfer

Amounts are whole rupiah with '.' thousands separators. Debits are not
marked: the direction comes from the change in the running balance.

Direction rules:
  - money in from a 'ShopeePay' transfer is a top-up through the bank's
    virtual account, which the account holder makes from their own accounts:
    a transfer; so is money to or from an own name (owner_names);
  - other money in is income (bank interest, adjustments, payments from
    others); a refund cancels the purchase it returns when both are on the
    statement, otherwise it is income;
  - money out is spending, except transfers to an own name.

Descriptions are written so that account_balances() moves this account's
balance for transfers: 'TRF DARI ...' for money in (classify's untracked
incoming pattern) and 'TRANSFER DB / ...' for money to an own name.
"""
from __future__ import annotations

import re

from classify import Context

NAME = "seabank"
STRICT = True   # ingest refuses a statement whose balances do not reconcile

TYPES = ("Transfer", "Payment", "Top Up - eWallet", "Interest", "Tax",
         "Loan Repayment", "Adjustment")
_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_AMT = r"\d{1,3}(?:\.\d{3})*"
_PERIOD_RE = re.compile(r"(\d{2}) ([A-Z]{3}) (20\d{2}) to (\d{2}) ([A-Z]{3}) (20\d{2})")
_SUMMARY_RE = re.compile(rf"^SAVINGS ({_AMT}) ({_AMT}) ({_AMT}) ({_AMT})$", re.M)
_ROW_RE = re.compile(rf"^(\d{{2}}) ([A-Z]{{3}})\b ?(.*?) ?({_AMT}) ({_AMT})$")
_SKIP_RE = re.compile(r"^(?:BANK STATEMENT|S/N |DATE TRANSACTION|page \d+ of \d+"
                      r"|\d{2} [A-Z]{3} \d{4}$)")
_NUMBER_RE = re.compile(r"\d{6,}")


def _num(s: str) -> int:
    return int(s.replace(".", ""))


def detect(text: str) -> bool:
    return ("SEABANK ACCOUNT" in text and "SAVINGS - TRANSACTION DETAILS" in text
            and _SUMMARY_RE.search(text) is not None)


def _period(text: str) -> tuple[str, str] | None:
    m = _PERIOD_RE.search(text)
    if not m or m.group(2) not in _MONTHS or m.group(5) not in _MONTHS:
        return None
    return (f"{m.group(3)}-{_MONTHS[m.group(2)]:02d}-{m.group(1)}",
            f"{m.group(6)}-{_MONTHS[m.group(5)]:02d}-{m.group(4)}")


def _summary(text: str) -> tuple[int, int, int, int] | None:
    m = _SUMMARY_RE.search(text)
    return tuple(_num(g) for g in m.groups()) if m else None


def _raw_rows(text: str) -> tuple[list[dict], list[str]]:
    """Every transaction block with its signed amount, and layout problems."""
    period, summary = _period(text), _summary(text)
    if not period or not summary or "SAVINGS - TRANSACTION DETAILS" not in text:
        return [], ["statement period or account summary not found"]
    year = int(period[0][:4])
    balance = summary[0]
    body = text.split("SAVINGS - TRANSACTION DETAILS", 1)[1]
    rows, problems, pending, cur = [], [], [], None
    for raw in body.splitlines():
        line = raw.strip()
        if not line or _SKIP_RE.match(line):
            continue
        m = _ROW_RE.match(line)
        if m and m.group(2) in _MONTHS:
            if cur is not None:                       # previous block never closed
                problems.append(f"{cur['date']}: no transaction kind after "
                                f"{cur['amount']:,}")
                rows.append(cur)
            day, mon, mid, amount, new_balance = m.groups()
            amount, new_balance = _num(amount), _num(new_balance)
            change = new_balance - balance
            if abs(change) != amount:
                problems.append(f"{year}-{_MONTHS[mon]:02d}-{day}: balance moves "
                                f"{change:,} for an amount of {amount:,}")
            cur = {"date": f"{year}-{_MONTHS[mon]:02d}-{day}",
                   "amount": amount,
                   "signed": amount if change > 0 else -amount,
                   "balance": new_balance,
                   "parts": pending + ([mid] if mid else []),
                   "kind": None}
            balance, pending = new_balance, []
        elif cur is not None and line in TYPES:
            cur["kind"] = line
            rows.append(cur)
            cur = None
        elif cur is not None:
            cur["parts"].append(line)
        else:
            pending.append(line)
    if cur is not None:
        problems.append(f"{cur['date']}: no transaction kind after {cur['amount']:,}")
        rows.append(cur)
    return rows, problems


def _counterparty(r: dict) -> str:
    text = re.sub(r"\s+", " ", " ".join(r["parts"])).strip()
    return _NUMBER_RE.sub("[ACCT]", text)


def _is_own(who: str, ctx: Context) -> bool:
    """The counterparty's account is in an own name. SeaBank puts the
    account holder's name first ('BUDI SANTOSO BANK CONTOH ...'), so the name
    must lead: 'IBU BUDI SANTOSO' is someone else. A reversal of an own
    transfer ('Reversal - BUDI SANTOSO ...') counts too."""
    name = re.sub(r"^reversal\s*-\s*", "", re.sub(r"\s+", " ", who.lower()))
    return any(name.startswith(n) for n in ctx.owner_names)


def _describe(r: dict, ctx: Context) -> tuple[str, str]:
    """(description, direction) for one transaction block."""
    who, kind, money_in = _counterparty(r), r["kind"], r["signed"] > 0
    own = _is_own(who, ctx)
    if kind == "Interest":
        return ("SEABANK SAVINGS INTEREST", "income") if money_in else \
               ("SEABANK INTEREST CORRECTION", "expense")
    if kind == "Tax":
        return "SEABANK WITHHOLDING TAX", "expense" if not money_in else "income"
    if kind == "Adjustment":
        return "SEABANK ADJUSTMENT", "income" if money_in else "expense"
    if kind == "Loan Repayment":
        return f"SEABANK LOAN REPAYMENT {who}".strip(), "expense"
    if kind == "Top Up - eWallet":
        if who.lower() == "fee":
            return "SEABANK FEE TOP UP EWALLET", "expense"
        return f"EWALLET {who}", "expense"
    if money_in:
        if kind == "Transfer" and (who.lower() == "shopeepay" or own):
            return f"TRF DARI {who}", "transfer"
        if who.lower().startswith("refund"):
            return f"REFUND {who.split('-', 1)[-1].strip()}", "income"
        return f"TRANSFER CR / {who}" if kind == "Transfer" else who, "income"
    if kind == "Transfer" and own:
        return f"TRANSFER DB / {who}", "transfer"
    if kind == "Transfer":
        return f"TRANSFER {who}", "expense"
    return who, "expense"


def _cancel_refunds(rows: list[dict]) -> list[dict]:
    """Drop each refund together with the purchase it returns (same amount,
    same merchant, not later), so neither counts."""
    dropped: set[int] = set()
    for i, r in enumerate(rows):
        if not (r["kind"] == "Payment" and r["signed"] > 0
                and _counterparty(r).lower().startswith("refund")):
            continue
        merchant = _counterparty(r).split("-", 1)[-1].strip().lower()
        for j in range(i - 1, -1, -1):
            p = rows[j]
            if (j not in dropped and p["kind"] == "Payment" and p["signed"] == -r["signed"]
                    and _counterparty(p).lower() == merchant):
                dropped.update((i, j))
                break
    return [r for k, r in enumerate(rows) if k not in dropped]


def parse(text: str, source_type: str | None = "bank",
          ctx: Context | None = None) -> list[dict]:
    """Rows like parse_statement_local, plus 'signed' (credits positive)."""
    ctx = ctx or Context()
    raw, _problems = _raw_rows(text)
    out = []
    for r in _cancel_refunds(raw):
        desc, direction = _describe(r, ctx)
        out.append({"date": r["date"], "description": desc, "amount": r["amount"],
                    "direction": direction, "ambiguous": False,
                    "signed": r["signed"]})
    return out


def reconcile(text: str, rows: list[dict] | None = None) -> dict:
    """Every running balance follows, outgoing/incoming match the summary's
    totals, the last balance is the closing balance, and every block has a
    known kind. Checked on the statement's own lines (before refunds are
    netted out of the parsed rows)."""
    raw, problems = _raw_rows(text)
    summary = _summary(text)
    problems = list(problems)
    if summary:
        opening, total_out, total_in, closing = summary
        outs = -sum(r["signed"] for r in raw if r["signed"] < 0)
        ins = sum(r["signed"] for r in raw if r["signed"] > 0)
        if outs != total_out:
            problems.append(f"outgoing {outs:,} != summary {total_out:,}")
        if ins != total_in:
            problems.append(f"incoming {ins:,} != summary {total_in:,}")
        last = raw[-1]["balance"] if raw else opening
        if last != closing:
            problems.append(f"last balance {last:,} != ending balance {closing:,}")
    else:
        opening = closing = None
    for r in raw:
        if r["kind"] is None and not any(r["date"] in p for p in problems):
            problems.append(f"{r['date']}: unknown transaction kind")
    return {"period": _period(text), "opening": opening, "closing": closing,
            "rows": len(raw), "problems": problems, "ok": not problems}
