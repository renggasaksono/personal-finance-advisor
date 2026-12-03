"""BCA Tahapan (savings) e-statement parser. All data here is synthetic, laid
out the way pdfplumber extracts a real BCA 'REKENING TAHAPAN' statement."""
import pytest

import ingest_pdf
import ingest_sheet
from classify import Context
from pii import redact_field
from parsers import bca_tahapan, find_parser

HEADER = """\
REKENING TAHAPAN
KCP CONTOH
BUDI SANTOSO NO. REKENING : 1234567890
JL CONTOH NO 1 HALAMAN : {page} /2
PERIODE : OKTOBER 2026
JAKARTA 12345 MATA UANG : IDR
CATATAN:
• Apabila nasabah tidak melakukan sanggahan atas Laporan Mutasi
TANGGAL KETERANGAN CBG MUTASI SALDO
"""

STATEMENT = HEADER.format(page=1) + """\
01/10 SALDO AWAL 1,000,000.00
01/10 BIAYA ADM 19,000.00 DB
01/10 KR OTOMATIS NTRF@1000000001 13,500,000.00 14,481,000.00
@BCA00000000001
@
@PT MAJU JAYA
02/10 TRSF E-BANKING DB 0110/FTFVA/WS00001 2,000,000.00 DB
TANGGAL :01/10
12208/SHOPEEPAY
-
-
100000001
03/10 TRANSAKSI DEBIT TGL: 02/10 85,500.00 DB
TANGGAL :02/10 QRC014
00000.00INDOMARET CONTOH
05/10 KARTU KREDIT/PL 1005 WSID000000001 1,320,000.00 DB 11,075,500.00
0100 BCA CARD
4111111111111111
BUDI SANTOSO
Bersambung ke halaman berikut
""" + HEADER.format(page=2) + """\
07/10 BI-FAST DB BIF TRANSFER KE 1,000,000.00 DB
008
BUDI SANTOSO M-BCA
08/10 BI-FAST CR BIF TRANSFER DR 500,000.00
022
PT CONTOH KLIEN
09/10 TRSF E-BANKING DB 0910/ADSCY/0000100 0123 800,000.00 DB
00000000000001
CONTOH FINANCE PT
10/10 TARIKAN ATM 10/10 200,000.00 DB 9,575,500.00
31/10 BUNGA 86.73
31/10 PAJAK BUNGA 17.35 DB 9,575,569.38
SALDO AWAL : 1,000,000.00
MUTASI CR : 14,000,086.73 3
MUTASI DB : 5,424,517.35 8
SALDO AKHIR : 9,575,569.38
"""


def test_detect_and_registry():
    assert bca_tahapan.detect(STATEMENT)
    assert find_parser(STATEMENT) is bca_tahapan
    assert not bca_tahapan.detect("REKENING KARTU KREDIT\nTANGGAL REKENING : 03 JANUARI 2027")


def test_parse_rows_and_csv_style_descriptions():
    rows = bca_tahapan.parse(STATEMENT, "bank", Context(ewallets=frozenset()))  # ShopeePay untracked
    got = [(r["date"], r["amount"], r["direction"], r["description"]) for r in rows]
    assert got == [
        ("2026-10-01", 19_000, "expense", "BIAYA ADM"),
        ("2026-10-01", 13_500_000, "income",
         "KR OTOMATIS / NTRF@1000000001 @BCA00000000001 @ @PT MAJU JAYA"),
        ("2026-10-02", 2_000_000, "expense",
         "TRSF E-BANKING DB / 0110/FTFVA/WS00001 / 12208/SHOPEEPAY / 100000001"),
        ("2026-10-03", 85_500, "expense",
         "TRANSAKSI DEBIT / TGL: 1002 QRC 014 00000.00INDOMARET CONTOH"),
        ("2026-10-05", 1_320_000, "transfer",
         "KARTU KREDIT/PL / 0100 BCA CARD 4111111111111111 BUDI SANTOSO"),
        ("2026-10-07", 1_000_000, "expense",
         "BI-FAST DB / TRANSFER KE 008 BUDI SANTOSO M-BCA"),
        ("2026-10-08", 500_000, "income", "BI-FAST CR / TRANSFER DR 022 PT CONTOH KLIEN"),
        ("2026-10-09", 800_000, "expense",
         "TRSF E-BANKING DB / 0910/ADSCY/0000100 / 00000000000001 / CONTOH FINANCE PT"),
        ("2026-10-10", 200_000, "expense", "TARIKAN ATM / TARIKAN ATM 10/10"),
        ("2026-10-31", 87, "income", "BUNGA"),
        ("2026-10-31", 17, "expense", "PAJAK BUNGA"),
    ]


def test_descriptions_match_the_csv_import():
    """The same transactions as the BCA CSV export gives them come out with the
    same (redacted) merchant text, so classify/categorize rules apply alike."""
    csv = {  # date -> Description cell of the CSV export
        "2026-10-02": "TRSF E-BANKING DB\n0110/FTFVA/WS00001\n12208/SHOPEEPAY\n100000001",
        "2026-10-03": "TRANSAKSI DEBIT\nTGL: 1002 QRC 014 00000.00INDOMARET CONTOH",
        "2026-10-05": "KARTU KREDIT/PL\n0100 BCA CARD 4111111111111111 BUDI SANTOSO",
        "2026-10-07": "BI-FAST DB\nTRANSFER KE 008 BUDI SANTOSO M-BCA",
        "2026-10-01": "BIAYA ADM",
    }
    pdf = {}
    for r in bca_tahapan.parse(STATEMENT, "bank", Context()):
        pdf.setdefault(r["date"], r["description"])
    for date, cell in csv.items():
        assert redact_field(pdf[date]) == ingest_sheet._clean_description(cell)


def test_card_payment_is_expense_without_credit_account():
    rows = bca_tahapan.parse(STATEMENT, "bank", Context(has_credit_account=False))
    card = next(r for r in rows if r["description"].startswith("KARTU KREDIT"))
    assert card["direction"] == "expense"


def test_owner_transfer_is_transfer_when_owner_known():
    ctx = Context(owner_names=("budi santoso",))
    rows = bca_tahapan.parse(STATEMENT, "bank", ctx)
    bifast = next(r for r in rows if r["description"].startswith("BI-FAST DB"))
    assert bifast["direction"] == "transfer"


def test_reconcile_ok():
    check = bca_tahapan.reconcile(STATEMENT)
    assert check["ok"], check["problems"]
    assert check["opening"] == 100_000_000 and check["closing"] == 957_556_938
    assert check["period"] == (2026, 10)


@pytest.mark.parametrize("bad, expected", [
    # A misread amount breaks the running balance and the footer total.
    ("10/10 TARIKAN ATM 10/10 200,000.00 DB", "10/10 TARIKAN ATM 10/10 210,000.00 DB"),
    # A credit read as a debit.
    ("08/10 BI-FAST CR BIF TRANSFER DR 500,000.00", "08/10 BI-FAST CR BIF TRANSFER DR 500,000.00 DB"),
    # A footer that disagrees with the rows.
    ("SALDO AKHIR : 9,575,569.38", "SALDO AKHIR : 9,575,570.38"),
])
def test_reconcile_fails_loudly(bad, expected):
    check = bca_tahapan.reconcile(STATEMENT.replace(bad, expected))
    assert not check["ok"] and check["problems"]


def test_dropped_row_is_caught_by_counts():
    text = STATEMENT.replace("01/10 BIAYA ADM 19,000.00 DB\n", "")
    check = bca_tahapan.reconcile(text)
    assert not check["ok"]


def test_ingest_imports_and_dedups(tmp_path, monkeypatch, db_path):
    from init_db import connect
    conn = connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Savings', 'bank')")
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Card', 'credit')")
    conn.commit()
    conn.close()
    pdf = tmp_path / "stmt.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))

    assert ingest_pdf.ingest([pdf], db_path, "Savings", "bank", False, "m", False, False) == 11
    other = tmp_path / "stmt-copy.pdf"
    other.write_bytes(b"%PDF-1.4 synthetic copy")
    assert ingest_pdf.ingest([other], db_path, "Savings", "bank", False, "m", False, False) == 0

    conn = connect(db_path)
    types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM transactions GROUP BY type").fetchall())
    merchant = conn.execute(
        "SELECT merchant FROM transactions WHERE type='transfer'").fetchone()[0]
    conn.close()
    assert types == {"expense": 7, "income": 3, "transfer": 1}
    assert "4111111111111111" not in merchant      # card number redacted


def test_ingest_refuses_unreconciled_statement(tmp_path, monkeypatch, db_path):
    from init_db import connect
    conn = connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Savings', 'bank')")
    conn.commit()
    conn.close()
    bad = STATEMENT.replace("SALDO AKHIR : 9,575,569.38", "SALDO AKHIR : 9,575,570.38")
    pdf = tmp_path / "stmt.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (bad, "text"))
    with pytest.raises(SystemExit, match="did not reconcile"):
        ingest_pdf.ingest([pdf], db_path, "Savings", "bank", False, "m", False, False)
    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    conn.close()


def test_owner_password_only_pdf_opens_without_password(tmp_path):
    """Encrypted for permissions only: the empty user password opens it."""
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.encrypt(user_password="", owner_password="owner-only")
    p = tmp_path / "perm.pdf"
    with open(p, "wb") as f:
        w.write(f)
    assert ingest_pdf.is_encrypted(p)
    assert ingest_pdf._check_password(p, None) == ""
    assert ingest_pdf._check_password(p, "some-other-password") == ""
