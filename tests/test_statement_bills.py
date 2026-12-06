"""Card statement bill figures: each card parser's bill(), storing them at
import, and --backfill for statements already imported. Synthetic data only."""
import init_db
import ingest_pdf
from parsers import bca_cc, cents_to_rupiah, jenius_cc, mandiri_cc, statement_bill
from test_bca_cc import STATEMENT as BCA
from test_jenius_cc import STATEMENT as JENIUS
from test_mandiri_cc import STATEMENT as MANDIRI


def test_bill_per_parser():
    assert bca_cc.bill(BCA) == {"statement_date": "2027-01-03", "due_date": "2027-01-19",
                                "balance_due": 2_493_950, "minimum_payment": 124_698}
    assert mandiri_cc.bill(MANDIRI) == {"statement_date": "2026-11-23",
                                        "due_date": "2026-12-08",
                                        "balance_due": 1_412_346, "minimum_payment": 70_617}
    assert jenius_cc.bill(JENIUS) == {"statement_date": "2026-11-20",
                                      "due_date": "2026-12-08",
                                      "balance_due": 2_345_679, "minimum_payment": 117_284}


def test_statement_bill_needs_a_card_parser_and_due_date():
    assert statement_bill(None, BCA) is None
    assert statement_bill(object(), BCA) is None
    assert statement_bill(bca_cc, BCA.replace("TANGGAL JATUH TEMPO", "X")) is None
    assert cents_to_rupiah(None) is None and cents_to_rupiah(12_350) == 124


def _card_db(db_path):
    conn = init_db.connect(db_path)
    conn.execute("INSERT INTO accounts (name, type) VALUES ('Card', 'credit')")
    conn.commit()
    return conn


def _bill_row(conn):
    return conn.execute("SELECT statement_date, due_date, balance_due, minimum_payment "
                        "FROM statements").fetchone()


def test_import_stores_bill(db_path, tmp_path, monkeypatch, capsys):
    conn = _card_db(db_path)
    pdf = tmp_path / "card.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "_unlock", lambda p, pw: (BCA, "text", pw))
    ingest_pdf.ingest([pdf], db_path, "Card", "cc", False, "m", False, False)
    assert "bill: closed 2027-01-03, due 2027-01-19" in capsys.readouterr().out
    assert _bill_row(conn) == ("2027-01-03", "2027-01-19", 2_493_950, 124_698)
    conn.close()


def test_backfill_fills_imported_statement_only(db_path, tmp_path, monkeypatch, capsys):
    conn = _card_db(db_path)
    pdf = tmp_path / "card.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    monkeypatch.setattr(ingest_pdf, "_unlock", lambda p, pw: (BCA, "text", pw))
    ingest_pdf.ingest([pdf], db_path, "Card", "cc", False, "m", False, False)
    conn.execute("UPDATE statements SET statement_date=NULL, due_date=NULL, "
                 "balance_due=NULL, minimum_payment=NULL")
    conn.commit()
    n_txn = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    # Dry run reports but writes nothing.
    ingest_pdf.ingest([pdf], db_path, None, None, False, "m", True, False, backfill=True)
    assert _bill_row(conn) == (None, None, None, None)

    ingest_pdf.ingest([pdf], db_path, None, None, False, "m", False, False, backfill=True)
    assert _bill_row(conn) == ("2027-01-03", "2027-01-19", 2_493_950, 124_698)
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == n_txn

    # A file that was never imported is not imported by a backfill.
    new = tmp_path / "new.pdf"
    new.write_bytes(b"%PDF-1.4 other")
    capsys.readouterr()
    assert ingest_pdf.ingest([new], db_path, None, None, False, "m", False, False,
                             backfill=True) == 0
    assert "not imported yet" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 1
    conn.close()
