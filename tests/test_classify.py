"""Transfer rules depend on what the household tracks (classify.Context)."""
import pytest

from classify import Context, classify_direction, is_transfer, load_context

# BCA CSV descriptions (multi-line cells joined with ' / ').
CARD_PAY = "KARTU KREDIT/PL / 0100 BCA CARD [CARD] BUDI SANTOSO"
GOPAY_VA = "TRSF E-BANKING DB / 2609/FTFVA/WS00001 / 70001/GOPAY TOPUP / [PHONE]"
SHOPEE_VA = "TRSF E-BANKING DB / 0110/FTFVA/WS00001 / 12208/SHOPEEPAY / 100000001"
FLAZZ = "FLAZZ BCA / TOPUP08100000000 0000111122223333 000000000 000001"
OWN_OUT = "BI-FAST DB / TRANSFER KE 213 BUDI SANTOSO M-BCA"
OWN_IN = "BI-FAST CR / TRANSFER DR 008 BUDI SANTOSO"
OTHER_IN = "BI-FAST CR / TRANSFER DR 022 PT CONTOH KLIEN"
SHOP_QR = "TRANSAKSI DEBIT / TGL: 1003 QR 014 00000.00BUDI SANTOSO CAFE"

TRACKS_ALL = Context(has_credit_account=True, ewallets=frozenset({"gopay", "shopeepay"}),
                     owner_names=("budi santoso",))
TRACKS_NONE = Context(has_credit_account=False, ewallets=frozenset(), owner_names=())


@pytest.mark.parametrize("line", [CARD_PAY, GOPAY_VA, SHOPEE_VA, OWN_OUT, OWN_IN])
def test_own_account_moves_are_transfers_when_tracked(line):
    assert is_transfer(line, "bank", TRACKS_ALL)


@pytest.mark.parametrize("line", [CARD_PAY, GOPAY_VA, SHOPEE_VA, OWN_OUT, OWN_IN])
def test_untracked_destination_is_not_a_transfer(line):
    """If the card / wallet / other account is never imported, the bank row is
    the only record of that money, so it must stay spending (or income)."""
    assert not is_transfer(line, "bank", TRACKS_NONE)


def test_wallet_matching_is_per_wallet():
    gopay_only = Context(ewallets=frozenset({"gopay"}))
    assert is_transfer(GOPAY_VA, "bank", gopay_only)
    assert not is_transfer(SHOPEE_VA, "bank", gopay_only)   # ShopeePay not tracked


@pytest.mark.parametrize("line", [
    FLAZZ,                                     # e-money card, not a tracked wallet
    "TOP UP PULSA TELKOMSEL 100.000",          # phone credit
    "NOVOTEL TOPUP DEPOSIT 500.000",           # 'ovo' inside a word is not OVO
    OTHER_IN,                                  # someone else paying in
    SHOP_QR,                                   # owner name, but a shop payment
    "BI-FAST DB / BIAYA TXN KE 213 BUDI SANTOSO M-BCA",   # the transfer's fee
])
def test_not_transfers(line):
    assert not is_transfer(line, "bank", TRACKS_ALL)


def test_card_statement_payment_always_transfer():
    # Reading the card itself, so it is tracked by definition.
    assert classify_direction("PEMBAYARAN - MYBCA 1.320.000 CR", "cc", TRACKS_NONE) == "transfer"


def test_ewallet_statement_topup_always_transfer():
    assert classify_direction("Top Up 500.000", "ewallet", TRACKS_NONE) == "transfer"


def test_load_context(seeded_conn):
    seeded_conn.execute("INSERT INTO accounts (name, type) VALUES ('BCA Card', 'credit')")
    seeded_conn.execute("INSERT INTO family_profile (key, value) VALUES "
                        "('owner_names', ' Budi  Santoso , Siti Rahma')")
    ctx = load_context(seeded_conn)
    assert ctx.has_credit_account
    assert ctx.ewallets == {"gopay", "ovo"}          # seed e-wallet accounts
    assert ctx.owner_names == ("budi santoso", "siti rahma")
    assert is_transfer("BI-FAST DB / TRANSFER KE 009 SITI RAHMA", "bank", ctx)


# Payment into another bank's top-up VA: only the VA code says whose account it is.
OWN_VA = "TRSF E-BANKING DB / 0110/FTFVA/WS00001 / 77777/CONTOHBANK / [ACCT]"
WITH_REF = Context(has_credit_account=False, ewallets=frozenset(),
                   own_account_refs=("77777/contohbank",))


def test_own_account_ref_makes_a_transfer():
    assert is_transfer(OWN_VA, "bank", WITH_REF)
    assert classify_direction(OWN_VA, "bank", WITH_REF) == "transfer"


def test_own_account_ref_unset_stays_spending():
    assert classify_direction(OWN_VA, "bank", TRACKS_NONE) == "expense"


@pytest.mark.parametrize("line", [
    "TRANSAKSI DEBIT / TGL: 1003 QR 014 00000.00 77777/CONTOHBANK",   # no transfer word
    "TRSF E-BANKING DB / BIAYA / 77777/CONTOHBANK",                  # the fee
    "TRSF E-BANKING DB / 0110/FTFVA/WS00001 / 88888/OTHERBANK / [ACCT]",
])
def test_own_account_ref_needs_a_matching_transfer(line):
    assert not is_transfer(line, "bank", WITH_REF)


def test_load_context_reads_own_account_refs(seeded_conn):
    seeded_conn.execute("INSERT INTO family_profile (key, value) VALUES "
                        "('own_account_refs', ' 77777/ContohBank , 99999/X ')")
    ctx = load_context(seeded_conn)
    assert ctx.own_account_refs == ("77777/contohbank", "99999/x")
    assert ctx.owner_names == ()
    assert is_transfer(OWN_VA, "bank", ctx)


def test_seed_without_card_or_owner(seeded_conn):
    ctx = load_context(seeded_conn)
    assert not ctx.has_credit_account and ctx.owner_names == ()
    assert classify_direction("PEMBAYARAN KARTU KREDIT BCA 3.000.000", "bank", ctx) == "expense"


@pytest.mark.parametrize("line,expected", [
    (CARD_PAY, True),
    ("PEMBAYARAN KARTU KREDIT BCA 3.000.000", True),
    ("BIAYA KARTU KREDIT", False),
    (GOPAY_VA, False),
    (OWN_OUT, False),
])
def test_is_card_payment(line, expected):
    from classify import is_card_payment
    assert is_card_payment(line) is expected


@pytest.mark.parametrize("line, expected", [
    ("DB OTOMATIS / BUKA E-DEPOSITO NO REK:[ACCT] WS00001", "transfer"),
    ("KR OTOMATIS / CAIR E-DEPOSITO NO REK:[ACCT] WS00001", "transfer"),
])
def test_time_deposit_is_transfer(line, expected):
    assert classify_direction(line, "bank", Context()) == expected


@pytest.mark.parametrize("line, sign", [
    ("BI-FAST DB / TRANSFER KE 008 BUDI SANTOSO M-BCA", -1),
    ("BI-FAST CR / TRANSFER DR 008 BUDI SANTOSO", 1),
    ("SWITCHING CR / DR 008 BUDI SANTOSO /PLAZA", 1),
    ("KR OTOMATIS / NTRF@[ACCT]", 1),
    ("BIAYA ADM", 0),
])
def test_bank_direction(line, sign):
    from classify import bank_direction
    assert bank_direction(line) == sign


# BCA puts a free-text note before the recipient, the last ' / ' segment.
NOTE_NAMES_OWNER = ("TRSF E-BANKING DB / 1611/FTSCY/WS00001 / 290000.00 / "
                    "Budi Santoso jersey / ANI WIJAYA")
TO_OWNER_WITH_NOTE = ("TRSF E-BANKING DB / 1611/FTSCY/WS00001 / 500000.00 / "
                      "uang belanja / BUDI SANTOSO")


def test_owner_name_in_the_note_only_is_spending():
    assert classify_direction(NOTE_NAMES_OWNER, "bank", TRACKS_ALL) == "expense"


def test_owner_as_recipient_is_a_transfer():
    assert classify_direction(TO_OWNER_WITH_NOTE, "bank", TRACKS_ALL) == "transfer"


GOPAY_TO_OTHER = "TRSF E-BANKING DB / 2609/FTFVA/WS00001 / 70001/GOPAY TOPUP / 081200000000"
GOPAY_TO_MINE = "TRSF E-BANKING DB / 2609/FTFVA/WS00001 / 70001/GOPAY TOPUP / 081299999999"
NOT_MY_GOPAY = Context(has_credit_account=True, ewallets=frozenset({"gopay"}),
                       untracked_wallet_refs=("081200000000",))


def test_topup_to_an_untracked_wallet_is_spending():
    assert classify_direction(GOPAY_TO_OTHER, "bank", NOT_MY_GOPAY) == "expense"
    assert classify_direction(GOPAY_TO_MINE, "bank", NOT_MY_GOPAY) == "transfer"


def test_load_context_reads_untracked_wallet_refs(seeded_conn):
    seeded_conn.execute("INSERT INTO family_profile (key, value) VALUES "
                        "('untracked_wallet_refs', ' 081200000000 ')")
    ctx = load_context(seeded_conn)
    assert ctx.untracked_wallet_refs == ("081200000000",)
    assert not is_transfer(GOPAY_TO_OTHER, "bank", ctx)
    assert is_transfer(GOPAY_TO_MINE, "bank", ctx)
