#!/usr/bin/env python3
"""Import Travelio owner reports (PDF) per apartment.

Reads three kinds of file (as downloaded from the Travelio partner portal):
  *-monthly-statement-*  owner statement ('AP Detail'): rent, commission (Biaya
                         Jasa), VAT, deductions (Hutang: insurance, work orders),
                         transfer amount and paid date -> property_statements
  *-monthly-booking-*    booking report: check-in / check-out per booking
                         -> property_bookings (nights, occupancy)
  *-bill-statement-*     utility meter readings per guest: skipped (they name
                         the guest, and the amounts already appear on the
                         statement as reimbursement lines)

Each statement is checked against its own totals (Total Pendapatan, Total
Hutang, Jumlah Transfer) before anything is stored. Unit numbers, bank account
details, guest names and free-text descriptions are never stored. A re-download
of the same month replaces the earlier version, except that a paid version is
never replaced by an unpaid one. After importing, Travelio payouts already in
your bank ledger are re-typed as transfers (see rental.py).

A month whose costs exceed its income prints 'Jumlah Transfer 0' and moves the
shortfall to the next statement ('Transferred to MS <month> <year> -N'). It is
stored with a negative net payout, so the costs count in the month they
happened. If the next statement then lists that shortfall as a deduction, it is
rejected instead of counting the same costs twice.

Usage:
    python scripts/ingest_travelio.py data/inbox/travelio/            # dry run
    python scripts/ingest_travelio.py data/inbox/travelio/ --commit
    python scripts/ingest_travelio.py FILE.pdf [FILE.pdf ...] --commit --db data/finance.db
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rental  # noqa: E402
from init_db import DEFAULT_DB, connect  # noqa: E402

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
_MON3 = {m[:3]: i for m, i in MONTHS.items()}
_MON3.update({"mei": 5, "agu": 8, "okt": 10, "des": 12})

_NUM = r"-?\d[\d,]*"
_ITEM_RE = re.compile(rf"^(\d{{1,3}}) (.*?)\s*({_NUM}) ({_NUM}) ({_NUM})$")
_TOTAL_RE = {k: re.compile(rf"^{k} ({_NUM}) ({_NUM}) ({_NUM})$", re.M)
             for k in ("Total Pendapatan", "Total Hutang")}
_REIMB_RE = re.compile(r"tagihan|internet|\bipl\b|listrik|\bair\b|water|electric|deposit", re.I)
_INSURANCE_RE = re.compile(r"insurance|asuransi|all\s*risk", re.I)
_MAINT_RE = re.compile(r"\bWO-|\bPO\d|maintenance|perbaikan|ganti|servis|service|"
                       r"freon|bocor|rusak|repair", re.I)
_BOOKING_REF_RE = re.compile(r"Booking ID\s+([A-Z0-9]{8,})")


class ParseError(ValueError):
    pass


def _n(s: str) -> int:
    return int(s.replace(",", ""))


def pdf_text(path: Path) -> str:
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def kind_of(name: str, text: str) -> str | None:
    low = name.lower()
    if "bill-statement" in low or text.lstrip().startswith("Utilities Consumption"):
        return "bill"
    if "monthly-booking" in low or "Monthly Booking Report" in text[:200]:
        return "booking"
    if "monthly-statement" in low or "AP Detail" in text[:200]:
        return "statement"
    return None


# --------------------------------------------------------------------------
# Owner statement
# --------------------------------------------------------------------------

def _statement_header(text: str) -> tuple[str, str]:
    """(listing title, 'YYYY-MM'). The title wraps around the month: 'Property
    Name : X By Month : August 2024' with the rest ('Travelio', or 'at
    Some City By Travelio') on the next line, before 'Bank :'."""
    m = re.search(r"Property Name\s*:\s*(.*?)\s+Month\s*:\s*([A-Za-z]+)\s+(\d{4})[^\n]*\n([^\n]*)", text)
    if not m:
        raise ParseError("no 'Property Name ... Month' header")
    mon = MONTHS.get(m.group(2).lower())
    if not mon:
        raise ParseError(f"unknown month name {m.group(2)!r}")
    title = m.group(1)
    if not re.match(r"\s*(Bank|Account)\b", m.group(4)):
        title += " " + m.group(4).strip()
    return title, f"{m.group(3)}-{mon:02d}"


def _items(block: str) -> list[dict]:
    """Numbered line items of a section; continuation lines join the item."""
    items: list[dict] = []
    for line in block.splitlines():
        line = line.strip()
        m = _ITEM_RE.match(line)
        if m:
            items.append({"desc": m.group(2), "amount": _n(m.group(3)),
                          "commission": _n(m.group(4)), "vat": _n(m.group(5))})
        elif items and not line.startswith(("Subtotal", "Total")):
            items[-1]["desc"] += " " + line
    return items


def _income_kind(it: dict) -> str:
    if it["commission"]:
        return "rent"
    return "reimbursement" if _REIMB_RE.search(it["desc"]) else "rent"


def _cost_kind(it: dict) -> str:
    if _INSURANCE_RE.search(it["desc"]):
        return "insurance"
    if _MAINT_RE.search(it["desc"]):
        return "maintenance"
    return "other_cost"


def _paid(text: str, month: str, net: int) -> tuple[str | None, int | None]:
    """'Paid 14 Sep 9,999,999' (no year: the first such date after the month).
    The same Paid line is sometimes printed twice, so the amount paid is
    Jumlah Transfer minus the 'Net Balance' still owed, when that is printed."""
    hits = re.findall(rf"^Paid (\d{{1,2}}) ([A-Za-z]{{3}})[a-z]* ({_NUM})", text, re.M)
    if not hits:
        return None, None
    bal = re.search(rf"^Net Balance ({_NUM})", text, re.M)
    amount = net - _n(bal.group(1)) if bal else sum(_n(a) for _, _, a in dict.fromkeys(hits))
    y, sm = int(month[:4]), int(month[5:7])
    day, mon, _ = hits[-1]
    pm = _MON3.get(mon.lower())
    if not pm:
        raise ParseError(f"unknown month in paid date {mon!r}")
    py = y + 1 if pm < sm else y
    return f"{py}-{pm:02d}-{int(day):02d}", amount


def _next_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"


def _carried_forward(text: str, month: str) -> int | None:
    """Shortfall moved to the next month's statement (negative), from 'As of 31
    Aug - Transferred to MS September 2030 -123,456'. None when not printed or
    when it names another month."""
    m = re.search(rf"Transferred to MS ([A-Za-z]+) (\d{{4}}) ({_NUM})\s*$", text, re.M)
    if not m:
        return None
    mon = MONTHS.get(m.group(1).lower())
    if not mon or f"{m.group(2)}-{mon:02d}" != _next_month(month):
        return None
    return _n(m.group(3))


def parse_statement(text: str) -> dict:
    """Parse one owner statement. Raises ParseError when its lines don't add up
    to its printed totals."""
    title, month = _statement_header(text)
    tp = _TOTAL_RE["Total Pendapatan"].search(text)
    jt = re.search(rf"^Jumlah Transfer ({_NUM})", text, re.M)
    if not tp or not jt:
        raise ParseError("missing 'Total Pendapatan' or 'Jumlah Transfer'")
    start = text.find("No. Description") if "No. Description" in text else text.find("Nomor Deskripsi")
    income_block = text[start:tp.start()]
    th = _TOTAL_RE["Total Hutang"].search(text, tp.end())
    cost_block = text[tp.end():th.start()] if th else ""

    lines = []
    for it in _items(income_block):
        ref = _BOOKING_REF_RE.search(it["desc"])
        lines.append({"kind": _income_kind(it), "amount": it["amount"], "commission": it["commission"],
                      "vat": it["vat"], "booking_ref": ref.group(1) if ref else None})
    n_income = len(lines)
    for it in _items(cost_block):
        lines.append({"kind": _cost_kind(it), "amount": it["amount"], "commission": it["commission"],
                      "vat": it["vat"], "booking_ref": None})

    income, costs = lines[:n_income], lines[n_income:]
    for label, group, total in (("Total Pendapatan", income, tp),
                                ("Total Hutang", costs, th)):
        want = tuple(_n(x) for x in total.groups()) if total else (0, 0, 0)
        got = (sum(x["amount"] for x in group), sum(x["commission"] for x in group),
               sum(x["vat"] for x in group))
        if got != want:
            raise ParseError(f"{label}: line items don't add up to the printed total")

    st = {
        "title": title, "month": month, "lines": lines,
        "rent_owner": sum(x["amount"] for x in income if x["kind"] == "rent"),
        "reimbursements": sum(x["amount"] for x in income if x["kind"] == "reimbursement"),
        "commission": sum(x["commission"] for x in income),
        "fee_vat": -sum(x["vat"] for x in income),
        "deductions": -sum(x["amount"] for x in costs),
        "deductions_vat": -sum(x["vat"] for x in costs),
        "net_payout": _n(jt.group(1)),
    }
    computed = (st["rent_owner"] + st["reimbursements"] - st["fee_vat"]
                - st["deductions"] - st["deductions_vat"])
    if (st["net_payout"] == 0 and computed < 0
            and _carried_forward(text, month) == computed):
        st["net_payout"] = computed      # nothing paid out; the shortfall is owed
    if computed != st["net_payout"]:
        raise ParseError("Jumlah Transfer doesn't match income - VAT - deductions")
    st["paid_date"], st["paid_amount"] = _paid(text, month, st["net_payout"])
    return st


# --------------------------------------------------------------------------
# Booking report
# --------------------------------------------------------------------------

_BOOKING_RE = re.compile(
    r"^\d+ (\d{2}/\d{2}/\d{4}) ([A-Z0-9]{6,}) (\d{2}/\d{2}/\d{4}) (\d{2}/\d{2}/\d{4}) "
    r"(Yes|No) IDR ([\d,]+)$", re.M)


def _dmy(s: str) -> str:
    return datetime.strptime(s, "%d/%m/%Y").date().isoformat()


def parse_booking_report(text: str) -> dict:
    m = re.search(r"Property Name:\s*(.+)", text)
    if not m:
        raise ParseError("no 'Property Name:' line")
    bookings = []
    for booked, ref, ci, co, ns, amount in _BOOKING_RE.findall(text):
        b = {"booked_date": _dmy(booked), "booking_ref": ref, "check_in": _dmy(ci),
             "check_out": _dmy(co), "no_show": ns == "Yes", "amount": _n(amount)}
        if b["check_out"] <= b["check_in"]:
            raise ParseError("a booking checks out before it checks in (date format?)")
        bookings.append(b)
    total = re.search(r"^Total IDR ([\d,]+)", text, re.M)
    # Amounts are printed rounded: allow 1 rupiah of rounding per booking.
    if total and abs(sum(b["amount"] for b in bookings) - _n(total.group(1))) > len(bookings):
        raise ParseError("bookings don't add up to the report total")
    return {"title": m.group(1).strip(), "bookings": bookings}


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------

def collect(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.pdf")) if p.is_dir() else [p]
    return files


def _cost_lines(lines) -> Counter:
    """Deduction lines as a multiset of (owner amount, VAT)."""
    return Counter((ln["amount"], ln["vat"]) for ln in lines if ln["kind"] in rental.CAT_BY_KIND)


def _shortfalls(conn, docs: list[dict]) -> dict[tuple[str, str], tuple[int, Counter]]:
    """{(listing key, month): (shortfall, its cost lines)} for statements with a
    negative net payout, both stored ones and those in this batch."""
    out = {}
    for sid, key, month, net in conn.execute(
            "SELECT s.id, p.listing_key, s.month, s.net_payout FROM property_statements s "
            "JOIN properties p ON p.id=s.property_id WHERE s.net_payout < 0").fetchall():
        lines = [dict(zip(("kind", "amount", "vat"), r)) for r in conn.execute(
            "SELECT kind, amount, vat FROM property_statement_lines WHERE statement_id=?", (sid,))]
        out[(key, month)] = (net, _cost_lines(lines))
    for d in docs:
        if d["net_payout"] < 0:
            out[(rental.listing_key(d["title"]), d["month"])] = (d["net_payout"], _cost_lines(d["lines"]))
    return out


def _repeats_shortfall(doc: dict, shortfalls: dict) -> str | None:
    """The previous month if `doc` deducts that month's shortfall again: as one
    line for the whole amount, or by repeating every one of its cost lines."""
    key = rental.listing_key(doc["title"])
    for (k, month), (net, before) in shortfalls.items():
        if k != key or _next_month(month) != doc["month"]:
            continue
        now = _cost_lines(doc["lines"])
        if any(amount + vat == net for amount, vat in now) or not before - now:
            return month
    return None


def import_files(conn, files: list[Path], commit: bool = True, log=print) -> dict:
    """Parse and store files. With commit=False nothing is written. Returns counts."""
    counts = {"statement": 0, "booking": 0, "bill_skipped": 0, "duplicate": 0,
              "kept_paid": 0, "error": 0, "bookings": 0, "new_properties": 0}
    seen: set[str] = set()
    parsed = []
    for f in files:
        data = f.read_bytes()
        h = hashlib.sha256(data).hexdigest()
        if h in seen or conn.execute("SELECT 1 FROM statements WHERE file_hash=?", (h,)).fetchone():
            counts["duplicate"] += 1
            continue
        seen.add(h)
        text = pdf_text(f)
        kind = kind_of(f.name, text)
        try:
            if kind == "bill":
                counts["bill_skipped"] += 1
                continue
            if kind == "statement":
                parsed.append((f, h, kind, parse_statement(text)))
            elif kind == "booking":
                parsed.append((f, h, kind, parse_booking_report(text)))
            else:
                raise ParseError("not a Travelio statement or booking report")
        except ParseError as e:
            counts["error"] += 1
            log(f"  skipped {f.name}: {e}")

    shortfalls = _shortfalls(conn, [d for _, _, kind, d in parsed if kind == "statement"])
    kept = []
    for item in parsed:
        f, _, kind, doc = item
        month = _repeats_shortfall(doc, shortfalls) if kind == "statement" else None
        if month:
            counts["error"] += 1
            log(f"  skipped {f.name}: deducts the shortfall already counted in {month}")
        else:
            kept.append(item)
    parsed = kept

    # Paid versions last, so they replace an unpaid download of the same month.
    parsed.sort(key=lambda x: (x[2] != "statement", bool(x[3].get("paid_date")), x[0].name))
    for f, h, kind, doc in parsed:
        if not commit:
            counts[kind] += 1
            counts["bookings"] += len(doc.get("bookings", []))
            continue
        pid, created = rental.get_or_create_property(conn, doc["title"])
        counts["new_properties"] += created
        if kind == "statement":
            res = rental.store_statement(conn, pid, doc, h)
            counts["kept_paid" if res == "kept" else "statement"] += 1
            period = (doc["month"] + "-01", rental.month_end(doc["month"]))
            rows = len(doc["lines"])
        else:
            counts["booking"] += 1
            counts["bookings"] += rental.store_bookings(conn, pid, doc["bookings"])
            days = [b["check_in"] for b in doc["bookings"]] + [b["check_out"] for b in doc["bookings"]]
            period = (min(days), max(days)) if days else (None, None)
            rows = len(doc["bookings"])
        conn.execute("INSERT INTO statements (file_hash, file_name, source_type, account_id, "
                     "period_start, period_end, row_count) VALUES (?,?,?,"
                     "(SELECT account_id FROM properties WHERE id=?),?,?,?)",
                     (h, f.name, f"travelio-{kind}", pid, period[0], period[1], rows))
    if commit:
        counts["linked_costs"] = rental.apply_rules(conn)
        retyped = rental.reconcile_payouts(conn)
        counts["payouts_retyped"] = len(retyped)
        counts["payouts_unmatched"] = sum(not r["matched"] for r in retyped)
        conn.commit()
    return counts


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Import Travelio owner reports (PDF).")
    ap.add_argument("paths", nargs="+", type=Path, help="PDF files or folders")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--commit", action="store_true",
                    help="write to the DB (default: dry run, parse and check only)")
    args = ap.parse_args(argv)
    if not args.db.exists():
        raise SystemExit(f"DB not found: {args.db}. Run init_db.py and migrate.py first.")
    conn = connect(args.db)
    try:
        counts = import_files(conn, collect(args.paths), commit=args.commit)
    finally:
        conn.close()
    mode = "Imported" if args.commit else "Dry run (nothing written; add --commit)"
    print(f"{mode}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
