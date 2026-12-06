"""Bank-specific statement parsers, tried before the generic local parser.

Each module exposes:
    NAME                      short label printed during ingest
    detect(text) -> bool      does this extracted text look like my layout?
    parse(text, source_type, ctx) -> list[dict]   rows like parse_statement_local
    reconcile(text, rows) -> dict   optional: totals check, with an 'ok' key
    bill(text) -> dict              card statements: statement_date, due_date,
                                    balance_due and minimum_payment (rupiah)
"""
from __future__ import annotations

from . import bca_cc, bca_tahapan, gopay, jenius_cc, mandiri_cc, permata, seabank

PARSERS = (bca_cc, mandiri_cc, jenius_cc, bca_tahapan, gopay, permata, seabank)


def find_parser(text: str):
    """The first bank-specific parser that recognises `text`, else None."""
    return next((p for p in PARSERS if p.detect(text)), None)


BILL_KEYS = ("statement_date", "due_date", "balance_due", "minimum_payment")


def statement_bill(parser, text: str) -> dict | None:
    """The bill figures of a card statement, or None (not a card parser, or
    no due date found)."""
    if parser is None or not hasattr(parser, "bill"):
        return None
    bill = parser.bill(text)
    return bill if bill and bill.get("due_date") else None


def cents_to_rupiah(cents: int | None) -> int | None:
    return None if cents is None else int(round(cents / 100))
