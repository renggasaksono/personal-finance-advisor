"""Jenius credit-card billing statement parser. All data here is synthetic,
laid out the way pdfplumber extracts a real Jenius statement."""
import pytest

import ingest_pdf
from classify import Context
from parsers import find_parser, jenius_cc

FOOTER = ("PT Bank SMBC Indonesia Tbk berizin dan diawasi oleh Otoritas Jasa "
          "Keuangan (OJK), SMBCI Care 1500 365 www.jenius.com\n"
          "dan merupakan peserta penjaminan LPS.")

# Newer layout: the bill payment carries CR, charges end with 'Total Rp.'.
STATEMENT = f"""\
BILLING STATEMENT NOVEMBER 2026
1 dari 3
Pemilik Kartu Utama INFORMASI TAGIHAN
Nomor Kartu Utama (d-Card) Total Tagihan Tanggal Cetak Tagihan
Rp. 2,345,678.90 20 November 2026
Kolektibilitas Pembayaran Minimum Tanggal Jatuh Tempo
Lancar Rp. 117,284.00 08 Desember 2026
Ringkasan
DESKRIPSI JUMLAH INFORMASI LIMIT
Tagihan Sebelumnya 3,000,000.00
Batas Kredit Sisa Kredit
Rp. 10,000,000.00 Rp. 7,654,321.10
Tagihan Saat Ini 845,678.90
Pembayaran Sebelumnya + 1,500,000.00 CR
Total Tagihan Rp. 2,345,678.90
{FOOTER}
BILLING STATEMENT NOVEMBER 2026
2 dari 3
TANGGAL TRANSAKSI TANGGAL PEMBUKUAN DESKRIPSI JUMLAH
Tagihan Sebelumnya 3,000,000.00
01 Nov 2026 01 Nov 2026 Pembayaran Kartu Kredit 1,500,000.00CR
d-Card
28 Okt 2026 29 Okt 2026 TOKO MAJU JAYA JAKARTA ID 150,000.00
02 Nov 2026 04 Nov 2026 WARUNG SEJAHTERA SG (SGD -2.00) 23,456.78CR
05 Nov 2026 06 Nov 2026 KEDAI CONTOH BANDUNG ID 223,456.78
18 Nov 2026 18 Nov 2026 INSTALLMENT - 3/12 @ TOKO ONLINE 12 MONTHS 200,000.00
20 Nov 2026 20 Nov 2026 RETAIL INTEREST 145,678.90
20 Nov 2026 20 Nov 2026 LATE PAYMENT FEE 100,000.00
20 Nov 2026 20 Nov 2026 BIAYA LAYANAN NOTIFIKASI 50,000.00
20 Nov 2026 20 Nov 2026 BIAYA MATERAI 0.00
Total Rp. 2,345,678.90
{FOOTER}
"""

# Older layout: uncredited payment under 'Pembayaran Tagihan', an installment
# conversion credit, a foreign charge with its merchant on the line above,
# and the informational Split Pay block.
OLD_STATEMENT = f"""\
BILLING STATEMENT MARET 2025
1 dari 4
Pemilik Kartu Utama
INFORMASI TAGIHAN
Nomor Kartu Utama (d-Card) Total Tagihan Tanggal Cetak Tagihan
Rp. 1,700,000.00 20 Maret 2025
Kolektibilitas Pembayaran Minimum Tanggal Jatuh Tempo
Lancar Rp. 85,000.00 08 April 2025
Ringkasan
DESKRIPSI JUMLAH
Tagihan Sebelumnya 2,000,000.00
Tagihan Saat Ini 700,000.00
Pembayaran Sebelumnya + 1,000,000.00 CR
Total Tagihan Rp. 1,700,000.00
{FOOTER}
BILLING STATEMENT MARET 2025
2 dari 4
d-Card
TANGGAL TRANSAKSI TANGGAL PEMBUKUAN DESKRIPSI JUMLAH
25 Feb 2025 26 Feb 2025 TOKO ELEKTRONIK JAKARTA ID 1,200,000.00
28 Feb 2025 28 Feb 2025 NEW RETAIL PAYMENT PLAN 1,200,000.00CR
CONTOH SOFTWARE USCA (USD 10.00)
27 Feb 2025 01 Mar 2025 160,000.00
(USD 1 = IDR 16,000.00)
28 Feb 2025 28 Feb 2025 INSTALLMENT - 1/12 @ PROGRAM INSTALLMENT JENIUS 100,000.00
05 Mar 2025 06 Mar 2025 TOKO MAJU JAYA JAKARTA ID 50,000.00CR
10 Mar 2025 11 Mar 2025 KEDAI CONTOH BANDUNG ID 490,000.00
Subtotal Rp. 700,000.00
Split Pay (Cicilan)
TANGGAL MULAI TANGGAL BERAKHIR DESKRIPSI JUMLAH
28 Feb 2025 28 Jan 2026 INSTALLMENT - 1/12 @ PROGRAM INSTALLMENT JENIUS 100,000.00/bulan
Tenor(1/ 12)
Subtotal Rp. 100,000.00
Pembayaran Tagihan
TANGGAL TRANSAKSI TANGGAL PEMBUKUAN DESKRIPSI JUMLAH
24 Feb 2025 24 Feb 2025 Pembayaran Kartu Kredit 1,000,000.00
{FOOTER}
"""


def test_detects_jenius_only():
    assert find_parser(STATEMENT) is jenius_cc
    assert find_parser(OLD_STATEMENT) is jenius_cc
    assert find_parser("05-OKT 06-OKT TOKO 150.000\nBCA") is None


def test_rows_dates_amounts_and_directions():
    rows = jenius_cc.parse(STATEMENT, "cc", Context())
    got = [(r["date"], r["amount"], r["direction"], r["description"]) for r in rows]
    assert got == [
        ("2026-11-01", 1_500_000, "transfer", "Pembayaran Kartu Kredit"),
        ("2026-10-28", 150_000, "expense", "TOKO MAJU JAYA JAKARTA ID"),
        ("2026-11-02", 23_457, "income", "WARUNG SEJAHTERA SG"),
        ("2026-11-05", 223_457, "expense", "KEDAI CONTOH BANDUNG ID"),
        ("2026-11-18", 200_000, "expense",
         "INSTALLMENT - 3/12 @ TOKO ONLINE 12 MONTHS"),
        ("2026-11-20", 145_679, "expense", "RETAIL INTEREST"),
        # A charge mentioning PAYMENT is still a charge, not a bill payment.
        ("2026-11-20", 100_000, "expense", "LATE PAYMENT FEE"),
        ("2026-11-20", 50_000, "expense", "BIAYA LAYANAN NOTIFIKASI"),
    ]


def test_old_layout_rows():
    rows = jenius_cc.parse(OLD_STATEMENT, "cc", Context())
    got = [(r["date"], r["amount"], r["direction"], r["description"]) for r in rows]
    assert got == [
        ("2025-02-25", 1_200_000, "expense", "TOKO ELEKTRONIK JAKARTA ID"),
        # Converting a purchase to installments is a credit, not a bill payment.
        ("2025-02-28", 1_200_000, "income", "NEW RETAIL PAYMENT PLAN"),
        ("2025-02-27", 160_000, "expense", "CONTOH SOFTWARE USCA"),
        ("2025-02-28", 100_000, "expense",
         "INSTALLMENT - 1/12 @ PROGRAM INSTALLMENT JENIUS"),
        ("2025-03-05", 50_000, "income", "TOKO MAJU JAYA JAKARTA ID"),
        ("2025-03-10", 490_000, "expense", "KEDAI CONTOH BANDUNG ID"),
        # No CR flag, but it sits under 'Pembayaran Tagihan'.
        ("2025-02-24", 1_000_000, "transfer", "Pembayaran Kartu Kredit"),
    ]


def test_summary_and_reconcile():
    r = jenius_cc.reconcile(STATEMENT)
    assert r["statement_date"] == "2026-11-20"
    assert r["due_date"] == "2026-12-08"
    assert r["previous_balance"] == 300_000_000
    assert r["total_balance"] == r["expected_balance"] == 234_567_890
    assert r["minimum_payment"] == 11_728_400
    assert r["ok"]


def test_old_layout_reconciles():
    r = jenius_cc.reconcile(OLD_STATEMENT)
    assert (r["statement_date"], r["due_date"]) == ("2025-03-20", "2025-04-08")
    assert r["payments"] == 100_000_000
    assert r["new_charges"] == 70_000_000
    assert r["ok"]


def test_reconcile_flags_a_missing_row():
    text = STATEMENT.replace(
        "20 Nov 2026 20 Nov 2026 RETAIL INTEREST 145,678.90\n", "")
    assert not jenius_cc.reconcile(text)["ok"]


def test_ingest_uses_jenius_parser(db_path, monkeypatch, tmp_path, capsys):
    import init_db
    conn = init_db.connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Jenius Credit Card', 'credit')")
    conn.commit()
    conn.close()
    pdf = tmp_path / "Jenius_CreditCardBillingStatement_test.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))
    monkeypatch.setattr(ingest_pdf, "_unlock", lambda p, pw: (STATEMENT, "text", pw))

    n = ingest_pdf.ingest([pdf], db_path, "Jenius Credit Card", "cc",
                          use_ai=False, model="x", dry_run=False, force=False)
    assert n == 8
    assert "[jenius-cc] totals reconcile" in capsys.readouterr().out

    conn = init_db.connect(db_path)
    types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM transactions GROUP BY type").fetchall())
    conn.close()
    assert types == {"expense": 6, "transfer": 1, "income": 1}

    # Re-importing the same statement adds nothing.
    assert ingest_pdf.ingest([pdf], db_path, "Jenius Credit Card", "cc",
                             use_ai=False, model="x", dry_run=False,
                             force=True) == 0


@pytest.mark.parametrize("line", [
    "Total Rp. 1,000.00",
    "Tagihan Sebelumnya 1,000.00",
    "Rp. 1,000.00 20 November 2026",
    "28 Feb 2025 28 Jan 2026 INSTALLMENT - 1/12 @ TOKO 100,000.00/bulan",
])
def test_non_transaction_lines_ignored(line):
    assert jenius_cc.parse(line) == []
