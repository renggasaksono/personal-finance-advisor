#!/usr/bin/env python3
"""Decide whether a statement line is spending, income, or a transfer.

Shared by the PDF and sheet importers so both apply identical rules.

A TRANSFER is money moving between the household's own accounts: it is
neither income nor spending. Getting this wrong in either direction skews the
numbers:
  - a card bill payment counted as spending double-counts every card charge;
  - but a top-up to an e-wallet you never import IS the only record of that
    spending, so calling it a transfer would make it vanish.
So transfer rules depend on what you actually track (Context): card payments
are transfers only if a 'credit' account exists, e-wallet top-ups only if that
wallet is one of your accounts, money to/from your own name only if
`owner_names` is set in the profile, and a rental operator's payout (Travelio)
only if its owner statements are imported (rental.py counts that income).

Some own-account moves never name you: a bank pays another bank's top-up
virtual account ('.../FTFVA/... 12345/SOMEBANK / ...') and only the VA code
says whose account it is. List such fragments in the profile's
`own_account_refs` (comma-separated, case-insensitive) and a transfer line
containing one is treated like an own-name transfer.

The reverse happens with e-wallets: a top-up to a GoPay account that is not
the one you import (a family member's, identified by the phone number on the
line) names a wallet brand you track but is still spending. List those
fragments in `untracked_wallet_refs` and such a top-up stays an expense.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

DIRECTIONS = ("expense", "income", "transfer")

# Credit markers -> money coming in. Deliberately strict: a standalone 'CR'
# flag (not the substring in 'CREDIT'), or explicit refund-type terms.
_CREDIT_RE = re.compile(r"\bCR\b|\brefund\b|\bcashback\b|\breversal\b", re.I)

# Card bill payment, as written on either statement.
_CARD_PAYMENT_RE = re.compile(
    r"\b(?:pembayaran|pemb\.?|bayar|byr|payment)\W*"
    r"(?:kartu\s*kredit|credit\s*card|kk|cc)\b"        # bank side
    r"|\b(?:pembayaran|payment)\W+(?:-\s*)?(?:terima\s*kasih|thank\s*you)",  # card side
    re.I)
# On a card statement, any 'payment' line is the bill being paid.
_PAYMENT_WORD_RE = re.compile(r"\b(?:pembayaran|payment)\b", re.I)
# On a bank statement, a card mentioned without a fee word is a bill payment
# (BCA: 'KARTU KREDIT/PL ... BCA CARD').
_CARD_MENTION_RE = re.compile(r"kartu\s*kredit|credit\s*card", re.I)
_FEE_RE = re.compile(r"\b(?:biaya|fee|iuran|annual|bunga|interest|denda)\b", re.I)

# E-wallet top-up: an explicit top-up word, or a payment into the wallet's
# virtual account (BCA: 'TRSF E-BANKING DB .../FTFVA/... 12208/SHOPEEPAY').
# 'TOP UP PULSA' (phone credit) names no wallet, so it stays spending.
_TOPUP_RE = re.compile(r"\btop[\s-]?up\b|topup|\bftfva\b", re.I)
# Letter-only boundaries: BCA glues wallet names to digits and slashes
# ('70001/GOPAY', '12208/SHOPEEPAY'), but 'NOVOTEL' must not read as OVO.
_EWALLET_RE = re.compile(
    r"(?<![a-z])(gopay|go-pay|ovo|dana|shopee\s*pay|linkaja|link\s*aja|isaku|flip)(?![a-z])",
    re.I)

# Payout from a rental operator into the bank: Travelio pays owners as
# PT Horizon Internusa ('BI-FAST CR / TRANSFER DR 014 HORIZON INTERNUSA').
# Only credits: a payment TO the operator stays spending.
_RENTAL_PAYOUT_RE = re.compile(r"travelio|horizon\s*internusa", re.I)
_INCOMING_RE = re.compile(r"\b(?:CR|KR)\b")


def is_rental_payout(line: str) -> bool:
    """A bank credit paying out rental income from an operator."""
    return bool(_RENTAL_PAYOUT_RE.search(line) and _INCOMING_RE.search(line))


# Opening or cashing a time deposit ('DB OTOMATIS / BUKA E-DEPOSITO',
# 'KR OTOMATIS / CAIR E-DEPOSITO'): savings moving between your own accounts.
_DEPOSIT_RE = re.compile(r"\bE-?DEPOSITO\b", re.I)

# A line that moves money by bank transfer (needed before an owner-name match
# counts: a QR payment to a shop that shares your name is still spending).
_TRANSFER_WORD_RE = re.compile(r"\b(?:transfer|trsf|trf|bi-fast|switching)\b", re.I)


def _wallet_key(name: str) -> str:
    return re.sub(r"[\s-]", "", name.lower())


@dataclass(frozen=True)
class Context:
    """What the household tracks. The defaults (used when no DB is at hand,
    e.g. in unit tests) assume everything is tracked: the pre-Context rules."""
    has_credit_account: bool = True
    ewallets: frozenset[str] | None = None        # wallet keys; None = any
    owner_names: tuple[str, ...] = ()
    own_account_refs: tuple[str, ...] = ()         # e.g. a top-up VA code
    untracked_wallet_refs: tuple[str, ...] = ()    # someone else's wallet id
    tracks_rental: bool = True                     # operator statements imported

    def tracks_wallet(self, line: str) -> bool:
        found = {_wallet_key(m) for m in _EWALLET_RE.findall(line)}
        if not found:
            return False
        low = re.sub(r"\s+", " ", line.lower())
        if any(r in low for r in self.untracked_wallet_refs):
            return False                  # a wallet of the same brand that isn't yours
        if self.ewallets is None:
            return True
        return any(f in w or w in f for f in found for w in self.ewallets)

    def mentions_owner(self, line: str) -> bool:
        low = re.sub(r"\s+", " ", line.lower())
        return any(n in low for n in self.owner_names)

    def mentions_own_account(self, line: str) -> bool:
        """The line's recipient is you, or the line carries one of your
        own-account references.

        Bank transfer lines put a free-text note before the recipient, who is
        the last ' / ' segment ('TRSF E-BANKING DB / ... / <note> / <name>').
        A note may mention you ('jersey for <owner>') while the money goes to
        someone else, so names are matched only in that last segment.
        """
        low = re.sub(r"\s+", " ", line.lower())
        recipient = low.rsplit(" / ", 1)[-1]
        return (any(n in recipient for n in self.owner_names)
                or any(r in low for r in self.own_account_refs))


def _profile_list(conn: sqlite3.Connection, key: str) -> tuple[str, ...]:
    """A comma-separated profile value, lower-cased with spaces collapsed."""
    row = conn.execute("SELECT value FROM family_profile WHERE key=?", (key,)).fetchone()
    return tuple(re.sub(r"\s+", " ", n.strip().lower())
                 for n in (row[0].split(",") if row and row[0] else []) if n.strip())


def load_context(conn: sqlite3.Connection) -> Context:
    accounts = conn.execute("SELECT name, type FROM accounts").fetchall()
    wallets = {_wallet_key(n) for n, t in accounts if t == "ewallet"}
    owners = _profile_list(conn, "owner_names")
    try:
        rental = conn.execute("SELECT 1 FROM properties LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:              # DB from before the rental tables
        rental = False
    return Context(
        has_credit_account=any(t == "credit" for _, t in accounts),
        ewallets=frozenset(wallets),
        owner_names=owners,
        own_account_refs=_profile_list(conn, "own_account_refs"),
        untracked_wallet_refs=_profile_list(conn, "untracked_wallet_refs"),
        tracks_rental=rental,
    )


def is_card_payment(line: str) -> bool:
    """A bank/wallet line paying a credit-card bill (not a card fee)."""
    return bool(_CARD_PAYMENT_RE.search(line) or (
        _CARD_MENTION_RE.search(line) and not _FEE_RE.search(line)))


def is_wallet_topup(line: str, ctx: "Context | None" = None) -> bool:
    """An e-wallet top-up line. With a Context, the wallet must be one the
    household tracks (a bank line naming it); without one, any top-up word
    (the wallet's own statement: 'GoPay top up')."""
    if not _TOPUP_RE.search(line):
        return False
    return ctx.tracks_wallet(line) if ctx is not None else True


def is_deposit(line: str) -> bool:
    """Opening or cashing a time deposit (E-DEPOSITO)."""
    return bool(_DEPOSIT_RE.search(line))


def is_owner_transfer(line: str, ctx: Context) -> bool:
    """A bank transfer to or from an account in your own name, or one listed in
    `own_account_refs` (not its fee)."""
    return bool((ctx.owner_names or ctx.own_account_refs)
                and _TRANSFER_WORD_RE.search(line)
                and ctx.mentions_own_account(line) and not _FEE_RE.search(line))


# Transfers whose other side is not a ledger account, written without a DB/CR
# marker (PermataBank): a loan instalment ('Interest LN Pay.', 'Principal LN
# Pay.'; the loan is a debts row kept by hand), a move to a savings plan
# ('PB KE ...'), or money arriving ('TRF INCOMING BIFAST DARI ...', 'PB DARI').
_UNTRACKED_OUT_RE = re.compile(r"\bLN Pay\b|^PB KE\b", re.I)
_UNTRACKED_IN_RE = re.compile(r"^(?:TRF\b.*?\bDARI|PB DARI)\b", re.I)


def untracked_transfer_sign(line: str) -> int:
    """-1 / +1 for a transfer that really leaves / reaches the account because
    its other side is not imported (see above); 0 if the line is not one."""
    if _UNTRACKED_OUT_RE.search(line):
        return -1
    if _UNTRACKED_IN_RE.search(line):
        return 1
    return 0


# The bank's own debit/credit marker, first one on the line ('BI-FAST DB',
# 'SWITCHING CR / DR 008 ...').
_BANK_MARKER_RE = re.compile(r"\b(DB|CR|KR)\b")


def bank_direction(line: str) -> int:
    """+1 for money in, -1 for money out, 0 if the line carries no marker."""
    m = _BANK_MARKER_RE.search(line)
    return 0 if not m else (-1 if m.group(1) == "DB" else 1)


def is_transfer(line: str, source_type: str | None = None,
                ctx: Context | None = None) -> bool:
    """True when the line moves money between the household's own accounts."""
    ctx = ctx or Context()
    if source_type == "cc" and (_CARD_PAYMENT_RE.search(line)
                                or _PAYMENT_WORD_RE.search(line)):
        return True                      # paying the card we are reading
    if _CARD_PAYMENT_RE.search(line) or (
            source_type == "bank" and _CARD_MENTION_RE.search(line)
            and not _FEE_RE.search(line)):
        return ctx.has_credit_account
    if _TOPUP_RE.search(line):
        if source_type == "ewallet":
            return True                  # the wallet we are reading was topped up
        if ctx.tracks_wallet(line):
            return True
    if ctx.tracks_rental and source_type != "cc" and is_rental_payout(line):
        return True                      # income already counted from the statement
    if source_type != "cc" and is_deposit(line):
        return True                      # savings parked in / back from a time deposit
    # Own-name transfer, but not its fee ('BI-FAST DB / BIAYA TXN KE 008 <owner>'):
    # the fee is money really paid to the bank.
    return is_owner_transfer(line, ctx)


def classify_direction(line: str, source_type: str | None = None,
                       ctx: Context | None = None) -> str:
    """'transfer', 'income' (credit markers) or 'expense' for one statement line."""
    if is_transfer(line, source_type, ctx):
        return "transfer"
    if _CREDIT_RE.search(line):
        return "income"
    return "expense"
