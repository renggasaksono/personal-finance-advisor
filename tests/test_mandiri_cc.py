"""Mandiri credit-card e-billing parser. All data here is synthetic, laid out
the way pdfplumber extracts a real Mandiri statement."""
import pytest

import ingest_pdf
from classify import Context
from parsers import find_parser, mandiri_cc

STATEMENT = """\
PT Bank Mandiri (Persero) Tbk
Call Center 14000 / +62 21 12345678
Tanggal Cetak / Jatuh Tempo
23-Nov-26 08-Dec-26
Tipe Kartu Nomor Kartu Nama Produk Total Tagihan Pembayaran Minimum
Card Type Card Number Product Name Total Balance (IDR) Minimum Payment (IDR)
Basic 4111 11** **** 1111 MANDIRI GOLD 1,412,345.67 70,617.28
Tanggal Transaksi Tanggal Pembukuan Keterangan Jumlah
Transaction Date Posting Date Description Amount (IDR)
BUDI SANTOSO 4111 11** **** 1111
Tagihan Bulan Lalu 2,500,000.00
28-Oct-26 29-Oct-26 TOKO MAJU JAYA JAKARTA 150,000.00
30-Oct-26 30-Oct-26 PULSA 081234567890 100,000.00
01-Nov-26 01-Nov-26 BUNGA CICILAN 0.00
02-Nov-26 02-Nov-26 CICILAN 0% 003/012 - WARUNG SEJAHTERA 333,333.33
05-Nov-26 05-Nov-26 LATE PAYMENT FEE 100,000.00
10-Nov-26 10-Nov-26 PAYMENT LIVIN BY - MANDIRI 2,000,000.00 CR
12-Nov-26 12-Nov-26 REFUND TOKO MAJU JAYA 50,000.00 CR
15-Nov-26 15-Nov-26 INTEREST 279,012.34
SUB-TOTAL 1,412,345.67
Hal Page 1 of 1
Pagu Kredit Sisa Pagu Kredit Sisa Tagihan Cicilan Kualitas Kredit Bunga Pembelanjaan
Credit limit (IDR) Available Credit Limit (IDR) Remaining Installment (IDR) Loan Performance Retail Interest
10,000,000.00 8,587,654.33 3,000,000.00 LANCAR 1.750 % perbulan atau 21.00 %
"""


def test_detects_mandiri_only():
    assert find_parser(STATEMENT) is mandiri_cc
    assert find_parser("05-OKT 06-OKT TOKO 150.000\nBCA") is None


def test_rows_dates_amounts_and_directions():
    rows = mandiri_cc.parse(STATEMENT, "cc", Context())
    got = [(r["date"], r["amount"], r["direction"], r["description"]) for r in rows]
    assert got == [
        ("2026-10-28", 150_000, "expense", "TOKO MAJU JAYA JAKARTA"),
        ("2026-10-30", 100_000, "expense", "PULSA 081234567890"),
        ("2026-11-02", 333_333, "expense", "CICILAN 0% 003/012 - WARUNG SEJAHTERA"),
        # A charge mentioning PAYMENT is still a charge, not a bill payment.
        ("2026-11-05", 100_000, "expense", "LATE PAYMENT FEE"),
        ("2026-11-10", 2_000_000, "transfer", "PAYMENT LIVIN BY - MANDIRI"),
        ("2026-11-12", 50_000, "income", "REFUND TOKO MAJU JAYA"),
        ("2026-11-15", 279_012, "expense", "INTEREST"),
    ]


def test_year_comes_from_each_row():
    text = STATEMENT.replace("28-Oct-26 29-Oct-26", "28-Dec-25 29-Dec-25")
    assert mandiri_cc.parse(text)[0]["date"] == "2025-12-28"


def test_summary_and_reconcile():
    r = mandiri_cc.reconcile(STATEMENT)
    assert r["statement_date"] == "2026-11-23"
    assert r["due_date"] == "2026-12-08"
    assert r["previous_balance"] == 250_000_000
    assert r["total_balance"] == r["subtotal"] == 141_234_567
    assert r["minimum_payment"] == 7_061_728
    assert r["ok"]


def test_reconcile_flags_a_missing_row():
    text = STATEMENT.replace(
        "15-Nov-26 15-Nov-26 INTEREST 279,012.34\n", "")
    assert not mandiri_cc.reconcile(text)["ok"]


def test_ingest_uses_mandiri_parser(db_path, monkeypatch, tmp_path, capsys):
    import init_db
    conn = init_db.connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Mandiri Credit Card', 'credit')")
    conn.commit()
    conn.close()
    pdf = tmp_path / "CC_ebilling_VISSA_test.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))
    monkeypatch.setattr(ingest_pdf, "_unlock", lambda p, pw: (STATEMENT, "text", pw))

    n = ingest_pdf.ingest([pdf], db_path, "Mandiri Credit Card", "cc",
                          use_ai=False, model="x", dry_run=False, force=False)
    assert n == 7
    assert "totals reconcile" in capsys.readouterr().out

    conn = init_db.connect(db_path)
    types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM transactions GROUP BY type").fetchall())
    conn.close()
    assert types == {"expense": 5, "transfer": 1, "income": 1}

    # Re-importing the same statement adds nothing.
    assert ingest_pdf.ingest([pdf], db_path, "Mandiri Credit Card", "cc",
                             use_ai=False, model="x", dry_run=False,
                             force=True) == 0


@pytest.mark.parametrize("line", [
    "SUB-TOTAL 1,000.00",
    "Tagihan Bulan Lalu 1,000.00",
    "23-Nov-26 08-Dec-26",
])
def test_non_transaction_lines_ignored(line):
    assert mandiri_cc.parse(line) == []
