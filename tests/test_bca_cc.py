"""BCA credit-card statement parser. All data here is synthetic, laid out the
way pdfplumber extracts a real BCA 'REKENING KARTU KREDIT' statement."""
import ingest_pdf
from classify import Context
from parsers import bca_cc, find_parser

STATEMENT = """\
REKENING KARTU KREDIT
BUDI SANTOSO A0/00000/N NOMOR CUSTOMER : 12345678
PT CONTOH SEJAHTERA TANGGAL REKENING : 03 JANUARI 2027
TANGGAL JATUH TEMPO : 19 JANUARI 2027
JL CONTOH NO 1
TAGIHAN BARU : RP 2.493.950
JAKARTA
PEMBAYARAN MINIMUM : RP 124.698
KUALITAS KREDIT : LANCAR
TANGGAL
KETERANGAN JUMLAH (RP)
TRANSAKSI PEMBUKUAN
VISA CARD
% SUKU BUNGA PEMBELANJAAN (bln/thn) 1,75/21,00
SALDO SEBELUMNYA 3.000.000
4111-11XX-XXXX-1111 BUDI SANTOSO
11-DES 12-DES TOKO MAJU JAYA JAKARTA ID 150.000
14-DES 15-DES SPBU 34.12345 TANGERANG ID 250.000
26-DES 26-DES CICILAN BCA KE 03 DARI 12, WARUNG SEJAHTERA 83.950
02-JAN 02-JAN TOKO MAJU JAYA JAKARTA ID 0
03-JAN 03-JAN PREMI BCA CREDIT LIFE 60.000
SUBTOTAL TRANSAKSI 543.950
03-JAN 03-JAN BIAYA BUNGA 40.000
03-JAN 03-JAN BIAYA KETERLAMBATAN PEMBAYARAN 100.000
16-DES 16-DES PEMBAYARAN - MBCA 1.100.000 CR
20-DES 20-DES REFUND TOKO MAJU JAYA 90.000 CR
SUBTOTAL 2.493.950
TOTAL 2.493.950
1 / 3
PROMO MENARIK DARI KARTU KREDIT BCA
BCA, SD 30 MEI 2027. INFO 1500888 BCA, SD 30 DES 2026. INFO 1500888
HINGGA 30 SEP 2027. INFO 1500888 KREDIT BCA, HINGGA 31 JANUARI
"""


def test_detects_bca_card_only():
    assert find_parser(STATEMENT) is bca_cc
    assert find_parser("05-Oct-26 06-Oct-26 TOKO 150,000.00\nmandiri") is None
    # A BCA bank (Tahapan) export is not a card statement.
    assert not bca_cc.detect("REKENING TAHAPAN\n01/10 TRSF E-BANKING 100.000")


def test_rows_dates_amounts_and_directions():
    rows = bca_cc.parse(STATEMENT, "cc", Context())
    got = [(r["date"], r["amount"], r["direction"], r["description"]) for r in rows]
    assert got == [
        # December rows on a January statement belong to the previous year.
        ("2026-12-11", 150_000, "expense", "TOKO MAJU JAYA JAKARTA ID"),
        # Digits inside the merchant are kept, not read as amounts.
        ("2026-12-14", 250_000, "expense", "SPBU 34.12345 TANGERANG ID"),
        ("2026-12-26", 83_950, "expense",
         "CICILAN BCA KE 03 DARI 12, WARUNG SEJAHTERA"),
        ("2027-01-03", 60_000, "expense", "PREMI BCA CREDIT LIFE"),
        ("2027-01-03", 40_000, "expense", "BIAYA BUNGA"),
        # A fee mentioning PEMBAYARAN is still a charge, not a bill payment.
        ("2027-01-03", 100_000, "expense", "BIAYA KETERLAMBATAN PEMBAYARAN"),
        ("2026-12-16", 1_100_000, "transfer", "PEMBAYARAN - MBCA"),
        ("2026-12-20", 90_000, "income", "REFUND TOKO MAJU JAYA"),
    ]


def test_promo_footer_lines_are_not_transactions():
    rows = bca_cc.parse(STATEMENT)
    assert all("INFO" not in (r["description"] or "") for r in rows)
    assert all(r["amount"] != 1_500_888 for r in rows)
    # The generic parser does pick these up, which is why BCA has its own.
    generic = ingest_pdf.parse_statement_local(STATEMENT, "cc", Context())
    assert any(r["amount"] == 1_500_888 for r in generic)


def test_summary_and_reconcile():
    check = bca_cc.reconcile(STATEMENT)
    assert check["statement_date"] == "2027-01-03"
    assert check["due_date"] == "2027-01-19"
    assert check["previous_balance"] == 3_000_000
    assert check["new_balance"] == 2_493_950
    assert check["minimum_payment"] == 124_698
    assert check["charges"] == 683_950
    assert check["credits"] == 1_190_000
    assert check["ok"]


def test_reconcile_flags_a_missing_row():
    text = STATEMENT.replace("14-DES 15-DES SPBU 34.12345 TANGERANG ID 250.000\n", "")
    check = bca_cc.reconcile(text)
    assert not check["ok"]
    assert check["new_balance"] - check["expected_balance"] == 250_000


def test_no_statement_date_means_no_rows():
    text = STATEMENT.replace("TANGGAL REKENING : 03 JANUARI 2027", "")
    assert not bca_cc.detect(text)
    assert bca_cc.parse(text) == []


def test_ingest_uses_bca_parser_and_dedups(tmp_path, monkeypatch, db_path):
    from init_db import connect
    conn = connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Card', 'credit')")
    conn.commit()
    conn.close()
    db = db_path
    pdf = tmp_path / "stmt.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))

    assert ingest_pdf.ingest([pdf], db, "Card", "cc", False, "m", False, False) == 8
    # The same statement again (as a different file) adds nothing.
    other = tmp_path / "stmt-copy.pdf"
    other.write_bytes(b"%PDF-1.4 synthetic copy")
    assert ingest_pdf.ingest([other], db, "Card", "cc", False, "m", False, False) == 0

    conn = connect(db)
    n_transfer = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE type='transfer'").fetchone()[0]
    conn.close()
    assert n_transfer == 1
