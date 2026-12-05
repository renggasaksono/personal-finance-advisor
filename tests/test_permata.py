"""PermataBank savings e-statement parser. All data here is synthetic, laid
out the way pdfplumber extracts a real 'Rekening Koran' PDF."""
from parsers import find_parser, permata

HEADER = """Rekening Koran
Account Statement
Periode Laporan 01 OKTOBER 2030 - 31 OKTOBER 2030
Statement Period
"""
FOOTER = """/Page {page}/04
PT Bank Permata, Tbk. berizin dan diawasi oleh dan Bank Indonesia
PermataBank.com | Permata Tel 1500-111 atau
"""

STATEMENT = HEADER + """Nama Produk Mata Uang Jumlah Rekening Saldo Saldo Rupiah
Product Name Currency No. of Account Balance Balance in IDR
Permata ME Saver IDR 1 3.988.000,00 3.988.000,00
PMD REGULAR-NO INS IDR 1 1.150.000,00 1.150.000,00
""" + FOOTER.format(page="01") + HEADER + """Nama Produk PMD REGULAR-NO INS terhadap rekening yg telah memenuhi
Tgl Trx. Tgl Valuta Uraian Trx.
SALDO AWAL 1.000.000,00
28/10 28/10 PB DARI 150.000,00 1.150.000,00
0 8:50:42 SI SETORAN BULANAN PPMD
Total 0,00 150.000,00
""" + FOOTER.format(page="02") + HEADER + """Nama Produk Permata ME Saver terhadap rekening yg telah memenuhi
Tgl Trx. Tgl Valuta Uraian Trx.
SALDO AWAL 2.000.000,00
01/10 01/10 TRF INCOMING BIFAST DARI BUDI SAN 1.000.000,00 3.000.000,00
TOSO PT BANK CONTOH
INDONESIA TBK 11:58:02
16/10 16/10 TRF DARI ANI 5.000.000,00 8.000.000,00
23/10 23/10 Biaya SMS Notifikasi Sep 30 12.000,00 7.988.000,00
28/10 28/10 PB KE 08: 150.000,00 7.838.000,00
50:42 SI SETORAN BULANAN PPMD
""" + FOOTER.format(page="03") + HEADER + """Nama Produk Permata ME Saver
29/10 29/10 Other Charge LN Pay. 10.000,00 7.828.000,00
1234
29/10 29/10 Interest LN Pay. 2.500.000,00 5.328.000,00
29/10 29/10 Principal LN Pay. 1.350.000,00 3.978.000,00
31/10 01/11 PENDAPATAN BUNGA 12.500,00 3.990.500,00
31/10 01/11 PAJAK ATAS BUNGA 2.500,00 3.988.000,00
Total 4.024.500,00 6.012.500,00
""" + FOOTER.format(page="04")


def test_detect_and_registry():
    assert permata.detect(STATEMENT)
    assert find_parser(STATEMENT) is permata
    assert not permata.detect("Rekening Koran\nsomething else")


def test_parse_only_me_saver_section():
    rows = permata.parse(STATEMENT)
    got = [(r["date"], r["description"], r["amount"], r["direction"]) for r in rows]
    assert got == [
        ("2030-10-01", "TRF INCOMING BIFAST DARI BUDI SAN TOSO PT BANK CONTOH "
                       "INDONESIA TBK", 1_000_000, "transfer"),
        ("2030-10-16", "TRF DARI ANI", 5_000_000, "transfer"),
        ("2030-10-23", "Biaya SMS Notifikasi Sep 30", 12_000, "expense"),
        ("2030-10-28", "PB KE SI SETORAN BULANAN PPMD", 150_000, "transfer"),
        ("2030-10-29", "Other Charge LN Pay. 1234", 10_000, "transfer"),
        ("2030-10-29", "Interest LN Pay.", 2_500_000, "transfer"),
        ("2030-10-29", "Principal LN Pay.", 1_350_000, "transfer"),
        ("2030-10-31", "PENDAPATAN BUNGA", 12_500, "income"),
        ("2030-10-31", "PAJAK ATAS BUNGA", 2_500, "expense"),
    ]
    assert [r["signed_cents"] for r in rows][:3] == [100_000_000, 500_000_000, -1_200_000]


def test_reconcile_ok():
    check = permata.reconcile(STATEMENT)
    assert check["ok"], check["problems"]
    assert (check["opening"], check["closing"]) == (200_000_000, 398_800_000)
    assert check["period"] == (2030, 10)


def test_reconcile_catches_wrong_total():
    bad = STATEMENT.replace("Total 4.024.500,00 6.012.500,00",
                            "Total 4.024.500,00 6.000.000,00")
    check = permata.reconcile(bad)
    assert not check["ok"]
    assert any("Total" in p for p in check["problems"])


def test_reconcile_catches_wrong_closing():
    bad = STATEMENT.replace("Permata ME Saver IDR 1 3.988.000,00 3.988.000,00",
                            "Permata ME Saver IDR 1 3.000.000,00 3.000.000,00")
    assert not permata.reconcile(bad)["ok"]


def test_untracked_transfer_sign():
    from classify import untracked_transfer_sign as sign
    assert sign("Principal LN Pay.") == -1
    assert sign("PB KE SI SETORAN BULANAN PPMD") == -1
    assert sign("TRF INCOMING BIFAST DARI BUDI") == 1
    assert sign("PB DARI SI SETORAN BULANAN PPMD") == 1
    # BCA lines carry their own DB/CR markers and must not match.
    assert sign("TRSF E-BANKING DB / 0110/FTSCY/WS00001 / 100000.00 / BUDI") == 0
    assert sign("BI-FAST CR / TRANSFER DR 014 BUDI") == 0


def test_ingest_and_balance_follows_statement(tmp_path, monkeypatch, seeded_db_path):
    import generate_snapshot as gs
    import ingest_pdf
    from init_db import connect
    conn = connect(seeded_db_path)
    conn.execute("INSERT INTO accounts (name, type, starting_balance) "
                 "VALUES ('Permata Test', 'bank', 2000000)")
    conn.commit()
    conn.close()
    pdf = tmp_path / "permata.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))
    assert ingest_pdf.ingest([pdf], seeded_db_path, "Permata Test", "bank",
                             False, "m", False, False) == 9
    conn = connect(seeded_db_path)
    try:
        aid = conn.execute("SELECT id FROM accounts WHERE name='Permata Test'").fetchone()[0]
        assert gs.account_balances(conn, "2030-10")[aid] == 3_988_000
        # Money in and the instalment are transfers: neither income nor spending.
        income = conn.execute("SELECT SUM(amount) FROM transactions WHERE account_id=? "
                              "AND type='income'", (aid,)).fetchone()[0]
        assert income == 12_500
    finally:
        conn.close()
