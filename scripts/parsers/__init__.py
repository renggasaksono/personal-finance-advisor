"""Bank-specific statement parsers, tried before the generic local parser.

Each module exposes:
    NAME                      short label printed during ingest
    detect(text) -> bool      does this extracted text look like my layout?
    parse(text, source_type, ctx) -> list[dict]   rows like parse_statement_local
    reconcile(text, rows) -> dict   optional: totals check, with an 'ok' key
"""
from __future__ import annotations

from . import bca_cc, bca_tahapan, gopay, jenius_cc, mandiri_cc, permata, seabank

PARSERS = (bca_cc, mandiri_cc, jenius_cc, bca_tahapan, gopay, permata, seabank)


def find_parser(text: str):
    """The first bank-specific parser that recognises `text`, else None."""
    return next((p for p in PARSERS if p.detect(text)), None)
