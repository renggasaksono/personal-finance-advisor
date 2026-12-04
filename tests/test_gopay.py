"""GoPay e-statement parser. All data here is synthetic, laid out the way
pdfplumber extracts a real 'GoPay Transaction History' PDF."""
import pytest

import generate_snapshot as gs
import ingest_pdf
from classify import Context
from init_db import connect
from parsers import find_parser, gopay

PAGE = ("E-statement Halaman {page} dari 2 Periode transaksi : "
        "1 Januari 2030 - 31 Januari 2030")

STATEMENT = PAGE.format(page=1) + """
Budi Santoso
Total Coins didapatkan Total Coins dipakai Total pemasukan Total pengeluaran
+6281200000000
25 12 Rp160.000 Rp158.988
budi@example.com
Tanggal Transaksi ID transaksi Metode pembayaran Jumlah
30/01/2030 Cashback 0820300130123252abCD GoPay Saldo Rp10.000
19:32 xY12zzID
21/01/2030 Cashback Warung Contoh 0220300121070524efGH GoPay Coins 25
14:05 Ab12CdID
21/01/2030 Warung Contoh, Jalan Panj 0120300121070513ijKL GoPay Saldo -Rp25.000
14:05 Ef34GhID
20/01/2030 Ditransfer ke Ani 0420300120145904mnOP GoPay Saldo -Rp30.000
21:59 Ij56KlID
17/01/2030 Terminal Contoh 0320300116235947qRSt GoPay Coins -Rp62.000
07:30 Mn78OpID
GoPay Saldo
17/01/2030 GoPay top up 0420300116235929tUVw GoPay Saldo Rp50.000
06:59 Qr90StIDE-statement Halaman 2 dari 2 Periode transaksi : 1 Januari 2030 - 31 Januari 2030
Tanggal Transaksi ID transaksi Metode pembayaran Jumlah
15/01/2030 Toko Online B120300115024845Cdef GoPay Saldo -Rp42.000
09:48 Uv12WxID
15/01/2030 GoPay top up 0520300115024740Wxyz GoPay Saldo Rp100.000
09:47 Yz34AbID"""

EMPTY = """E-statement Halaman 1 dari 1 Periode transaksi : 1 Maret 2030 - 31 Maret 2030
Budi Santoso
Total Coins didapatkan Total Coins dipakai Total pemasukan Total pengeluaran
+6281200000000
0 0 Rp0 Rp0
budi@example.com
Tanggal Transaksi ID transaksi Metode pembayaran Jumlah"""


def test_detect_and_registry():
    assert gopay.detect(STATEMENT) and gopay.detect(EMPTY)
    assert find_parser(STATEMENT) is gopay
    assert gopay.period(STATEMENT) == ("2030-01-01", "2030-01-31")


def test_parse_rows():
    rows = gopay.parse(STATEMENT)
    got = [(r["date"], r["description"], r["amount"], r["direction"]) for r in rows]
    assert got == [
        ("2030-01-30", "Cashback", 10_000, "income"),
        ("2030-01-21", "Warung Contoh, Jalan Panj", 25_000, "expense"),
        ("2030-01-20", "Ditransfer ke Ani", 30_000, "expense"),
        # Rp62.000 paid as 12 coins + Rp61.988 from the wallet.
        ("2030-01-17", "Terminal Contoh", 61_988, "expense"),
        ("2030-01-17", "GoPay top up", 50_000, "transfer"),
        ("2030-01-15", "Toko Online", 42_000, "expense"),
        ("2030-01-15", "GoPay top up", 100_000, "transfer"),
    ]
    # The id's second half comes from the next line, page header split off.
    assert rows[4]["external_ref"] == "0420300116235929tUVwQr90StID"
    assert rows[5]["external_ref"] == "B120300115024845CdefUv12WxID"
    assert gopay.parse(EMPTY) == []


def test_transfer_to_own_name_is_transfer():
    ctx = Context(owner_names=("ani",))
    rows = gopay.parse(STATEMENT, "ewallet", ctx)
    assert next(r for r in rows if r["description"] == "Ditransfer ke Ani")[
        "direction"] == "transfer"


def test_reconcile_ok():
    check = gopay.reconcile(STATEMENT)
    assert check["ok"], check["problems"]
    assert (check["money_in"], check["money_out"]) == (160_000, 158_988)
    assert gopay.reconcile(EMPTY)["ok"]


@pytest.mark.parametrize("bad, expected", [
    (STATEMENT.replace("Rp160.000 Rp158.988", "Rp160.000 Rp159.000"), "money out"),
    (STATEMENT.replace("25 12 Rp160.000", "30 12 Rp160.000"), "coins earned"),
    (STATEMENT.split("E-statement Halaman 2")[0], "pages"),
    (STATEMENT.replace("Saldo -Rp42.000", "Saldo -Rp41.000"), "money out"),
])
def test_reconcile_fails_loudly(bad, expected):
    check = gopay.reconcile(bad)
    assert not check["ok"]
    assert any(expected in p for p in check["problems"])


def test_ingest_and_snapshot(tmp_path, monkeypatch, seeded_db_path):
    conn = connect(seeded_db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Dompet Test', 'ewallet')")
    conn.commit()
    conn.close()
    pdf = tmp_path / "gopay.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "extract_text", lambda p, pw=None: (STATEMENT, "text"))
    assert ingest_pdf.ingest([pdf], seeded_db_path, "Dompet Test", "ewallet",
                             False, "m", False, False) == 7
    # A re-downloaded copy (different hash) adds nothing: the GoPay ids match.
    copy = tmp_path / "gopay-copy.pdf"
    copy.write_bytes(b"%PDF-1.4 synthetic copy")
    assert ingest_pdf.ingest([copy], seeded_db_path, "Dompet Test", "ewallet",
                             False, "m", False, False) == 0

    conn = connect(seeded_db_path)
    try:
        refs = conn.execute("SELECT COUNT(external_ref) FROM transactions "
                            "WHERE account_id=(SELECT id FROM accounts WHERE name='Dompet Test')"
                            ).fetchone()[0]
        assert refs == 7
        # Wallet cashback lowers spending; it is never household income.
        income, basis = gs.monthly_income(conn, "2030-01")
        assert basis == "baseline"
        assert gs.category_totals(conn, "2030-01")["(uncategorized)"] == \
            25_000 + 30_000 + 61_988 + 42_000 - 10_000
    finally:
        conn.close()


def test_topup_moves_money_from_bank_to_wallet(conn):
    conn.execute("INSERT INTO accounts (id, name, type, starting_balance) "
                 "VALUES (1, 'Tabungan', 'bank', 500000)")
    conn.execute("INSERT INTO accounts (id, name, type) VALUES (2, 'GoPay', 'ewallet')")
    from ingest_core import commit_transactions
    commit_transactions(conn, [
        ("2030-01-15", 100_000, "transfer", None,
         "TRSF E-BANKING DB / 1501/FTFVA/WS00001 / 70001/GOPAY TOPUP", 1, None, "statement", None),
        ("2030-01-15", 1_000, "expense", None, "Biaya top up GoPay", 1, None, "statement", None),
        ("2030-01-15", 99_000, "transfer", None, "GoPay top up", 2, None, "statement", None),
        ("2030-01-16", 42_000, "expense", None, "Toko Online", 2, None, "statement", None),
    ])
    assert gs.account_balances(conn, "2030-01") == {1: 399_000, 2: 57_000}
