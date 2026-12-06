"""SeaBank savings e-statement parser. All data here is synthetic, laid out
the way pdfplumber extracts a real SeaBank 'BANK STATEMENT' PDF."""
import pytest

from classify import Context
from parsers import find_parser, seabank

PAGE = """BANK STATEMENT
S/N S01-300331TESTTEST
01 APR 2030
DATE TRANSACTION OUTGOING (IDR) INCOMING (IDR) END BALANCE (IDR)
"""

STATEMENT = """BANK STATEMENT
S/N S01-300331TESTTEST
01 APR 2030
SITI RAHMA
SEABANK ACCOUNT: 900000000001 Contact Us
ACCOUNT SUMMARY
01 MAR 2030 to 31 MAR 2030
ACCOUNT STARTING BALANCE (IDR) TOTAL OUTGOING (IDR) TOTAL INCOMING (IDR) ENDING BALANCE (IDR)
SAVINGS 1.000.000 8.321.190 10.055.085 2.733.895
TOTAL: 2.733.895
SAVINGS - TRANSACTION DETAILS
DATE TRANSACTION OUTGOING (IDR) INCOMING (IDR) END BALANCE (IDR)
Savings Interest
01 MAR 85 1.000.085
Interest
ShopeePay
02 MAR 10.000.000 11.000.085
Transfer
Shopee
02 MAR 45.000 10.955.085
Payment
Refund - Shopee
03 MAR 45.000 11.000.085
Payment
GOPAY SITI
RAHMA
03 MAR 60.000 10.940.085
GoPay 081200000000
Top Up - eWallet
Fee
03 MAR 1.000 10.939.085
Top Up - eWallet
Savings Withholding
04 MAR Tax 190 10.938.895
Tax
""" + "page 1 of 2\n" + PAGE + """BUDI SANTOSO
04 MAR BANK CONTOH 1234567890 5.000.000 5.938.895
Transfer
IBU BUDI SANTOSO
05 MAR BANK CONTOH 2234567890 1.000.000 4.938.895
Transfer
ANI WIJAYA
06 MAR BANK LAIN 3234567890 200.000 4.738.895
Transfer
Warung Contoh 12
07 MAR 15.000 4.723.895
Payment
SeaBank Pinjam
28 MAR 2.000.000 2.723.895
Loan Repayment
SITI RAHMA
BANK LAIN
30 MAR 10.000 2.733.895
4234567890
Transfer
page 2 of 2
"""

OWNERS = Context(owner_names=("budi santoso", "siti rahma"))


def test_detect_and_registry():
    assert seabank.detect(STATEMENT)
    assert find_parser(STATEMENT) is seabank
    assert not seabank.detect("BANK STATEMENT\nsomething else")


def test_parse():
    rows = seabank.parse(STATEMENT, "bank", OWNERS)
    got = [(r["date"], r["description"], r["amount"], r["direction"]) for r in rows]
    assert got == [
        ("2030-03-01", "SEABANK SAVINGS INTEREST", 85, "income"),
        ("2030-03-02", "TRF DARI ShopeePay", 10_000_000, "transfer"),
        # the Shopee purchase and its refund cancel out
        ("2030-03-03", "EWALLET GOPAY SITI RAHMA GoPay [ACCT]", 60_000, "expense"),
        ("2030-03-03", "SEABANK FEE TOP UP EWALLET", 1_000, "expense"),
        ("2030-03-04", "SEABANK WITHHOLDING TAX", 190, "expense"),
        ("2030-03-04", "TRANSFER DB / BUDI SANTOSO BANK CONTOH [ACCT]", 5_000_000, "transfer"),
        ("2030-03-05", "TRANSFER IBU BUDI SANTOSO BANK CONTOH [ACCT]", 1_000_000, "expense"),
        ("2030-03-06", "TRANSFER ANI WIJAYA BANK LAIN [ACCT]", 200_000, "expense"),
        ("2030-03-07", "Warung Contoh 12", 15_000, "expense"),
        ("2030-03-28", "SEABANK LOAN REPAYMENT SeaBank Pinjam", 2_000_000, "expense"),
        ("2030-03-30", "TRF DARI SITI RAHMA BANK LAIN [ACCT]", 10_000, "transfer"),
    ]


def test_without_owner_names_own_transfers_are_spending_and_income():
    rows = {r["date"]: r for r in seabank.parse(STATEMENT, "bank", Context())}
    assert rows["2030-03-04"]["direction"] == "expense"      # the tax row comes first
    by_desc = {r["description"]: r["direction"] for r in seabank.parse(STATEMENT)}
    assert by_desc["TRANSFER BUDI SANTOSO BANK CONTOH [ACCT]"] == "expense"
    assert by_desc["TRANSFER CR / SITI RAHMA BANK LAIN [ACCT]"] == "income"
    assert by_desc["TRF DARI ShopeePay"] == "transfer"      # VA top-up


def test_unmatched_refund_is_income():
    text = STATEMENT.replace("Shopee\n02 MAR 45.000 10.955.085", "Toko A\n02 MAR 45.000 10.955.085")
    by_desc = {r["description"]: r for r in seabank.parse(text, "bank", OWNERS)}
    assert by_desc["REFUND Shopee"]["direction"] == "income"
    assert by_desc["Toko A"]["direction"] == "expense"


def test_reconcile_ok():
    check = seabank.reconcile(STATEMENT)
    assert check["ok"], check["problems"]
    assert (check["opening"], check["closing"], check["rows"]) == (1_000_000, 2_733_895, 13)


@pytest.mark.parametrize("old,new,problem", [
    ("SAVINGS 1.000.000 8.321.190", "SAVINGS 1.000.000 8.321.191", "outgoing"),
    ("10.055.085 2.733.895\nTOTAL", "10.055.085 2.733.896\nTOTAL", "ending balance"),
    ("Loan Repayment\n", "Mystery Kind\n", "kind"),
])
def test_reconcile_catches_problems(old, new, problem):
    check = seabank.reconcile(STATEMENT.replace(old, new, 1))
    assert not check["ok"]
    assert any(problem in p for p in check["problems"]), check["problems"]


def test_ingest_and_balance_follows_statement(tmp_path, monkeypatch, seeded_db_path):
    import generate_snapshot as gs
    import ingest_pdf
    from init_db import connect
    conn = connect(seeded_db_path)
    conn.execute("INSERT INTO accounts (name, type, starting_balance) "
                 "VALUES ('SeaBank Test', 'bank', 1000000)")
    conn.execute("INSERT OR REPLACE INTO family_profile (key, value) "
                 "VALUES ('owner_names', 'Budi Santoso, Siti Rahma')")
    conn.commit()
    conn.close()
    pdf = tmp_path / "seabank.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))
    assert ingest_pdf.ingest([pdf], seeded_db_path, "SeaBank Test", "bank",
                             False, "m", False, False) == 11
    conn = connect(seeded_db_path)
    try:
        aid = conn.execute("SELECT id FROM accounts WHERE name='SeaBank Test'").fetchone()[0]
        assert gs.account_balances(conn, "2030-03")[aid] == 2_733_895
        income = conn.execute("SELECT SUM(amount) FROM transactions WHERE account_id=? "
                              "AND type='income'", (aid,)).fetchone()[0]
        assert income == 85                                  # only the interest
    finally:
        conn.close()
