"""Travelio owner statements, rental ledger and per-property view.

All data here is synthetic: fake listings ('Apartment A/B Studio'), fake
booking codes and round amounts. The text mimics the layout pdfplumber
extracts from Travelio's partner reports.
"""
import http.client
import json
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

import dashboard
import generate_snapshot as gs
import ingest_travelio as it
import rental
import setup
from classify import Context, is_rental_payout, is_transfer, load_context
from ingest_core import commit_transactions

# Rent 4,000,000 owner share (commission 600,000, VAT -66,000), internet
# reimbursement 150,000; deductions: insurance -50,000 (VAT -5,500) and a work
# order -200,000 (VAT -22,000). Transfer = 4,150,000 - 66,000 - 250,000 - 27,500.
STATEMENT_A_AUG = """AP Detail
Property Name : Apartment A Studio at Contoh City By Month : August 2030
Travelio
Bank : PT. BANK CONTOH TBK.
Account No : 0000000000
Account Name : PEMILIK CONTOH
No. Description Amount Komisi PPn
Reservasi
Apartment A Studio at Contoh City By Travelio (AAAA1111)
1 Booking ID ABCD12345 (1-A/1) 4,000,000 600,000 -66,000
01/08/2030 - 31/08/2030
2 Internet Charges Booking ID 150,000 0 0
ABCD12345
Subtotal 4,150,000 600,000 -66,000
Total Pendapatan 4,150,000 600,000 -66,000
Hutang
Others
1 Hutang Atas Insurance 05/08/2030 -50,000 0 -5,500
2 Hutang Atas WO-ROTPM-0000000001- -200,000 0 -22,000
Ganti lampu kamar ('2030/08/05') | ('Tower A-Floor 1-
Unit 1') 05/08/2030
Subtotal -250,000 0 -27,500
Total Hutang -250,000 0 -27,500
Jumlah Transfer 3,806,500
*Total Pendapatan - PPn Travelio - Total Hutang - PPn Travelio
Paid 14 Sep 3,806,500
Paid 14 Sep 3,806,500
Net Balance 0
REMINDER!
"""
NET_A_AUG = 3_806_500

# Newer layout; the title wraps around 'Month'; paid in January next year.
STATEMENT_B_DEC = """AP Detail
Property Name : Apartment B Studio Month : December 2030
at Contoh City By Travelio
Bank : PT. BANK CONTOH TBK.
Pendapatan Pemasaran
Nomor Deskripsi Pendapatan Pemilik (Biaya Jasa) PPN
Reservasi
Apartment B Studio at Contoh City By Travelio (BBBB2222)
1 Booking ID 9F9F99999 2,000,000 300,000 -33,000
(2-B/2) 01/12/2030 -
31/12/2030
Subtotal 2,000,000 300,000 -33,000
Others ()
1 Booking ID 9F9F99999 500,000 0 0
(2-B/2), Tagihan IPL dan SF periode
01/12/2030 - 31/12/2030
Subtotal 500,000 0 0
Total Pendapatan 2,500,000 300,000 -33,000
Hutang
1 Hutang Atas -100,000 0 -11,000
Property All Risk
Insurance
Subtotal -100,000 0 -11,000
Total Hutang -100,000 0 -11,000
Jumlah Transfer 2,356,000
Paid 10 Jan 2,356,000
Net Balance 0
"""

BOOKINGS_A = """Monthly Booking Report
Account Name: Pemilik Contoh
Property Name: Apartment A Studio at Contoh City By Travelio
Month: 08/2030
No Date ID Check In Check Out No Show Amount
1 20/07/2030 ABCD12345 29/07/2030 02/08/2030 No IDR 1,000,000
2 21/07/2030 EFGH67890 10/08/2030 13/08/2030 Yes IDR 750,001
Total IDR 1,750,000
"""

PAYOUT_LINE = "BI-FAST CR / TRANSFER DR 014 HORIZON INTERNUSA"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def test_parse_statement_totals_and_kinds():
    st = it.parse_statement(STATEMENT_A_AUG)
    assert st["month"] == "2030-08"
    assert rental.listing_key(st["title"]) == "apartment a studio at contoh city"
    assert (st["rent_owner"], st["commission"], st["fee_vat"]) == (4_000_000, 600_000, 66_000)
    assert st["reimbursements"] == 150_000
    assert (st["deductions"], st["deductions_vat"]) == (250_000, 27_500)
    assert st["net_payout"] == NET_A_AUG
    # The Paid line is printed twice; Net Balance 0 means paid in full, once.
    assert (st["paid_date"], st["paid_amount"]) == ("2030-09-14", NET_A_AUG)
    kinds = [ln["kind"] for ln in st["lines"]]
    assert kinds == ["rent", "reimbursement", "insurance", "maintenance"]
    assert st["lines"][0]["booking_ref"] == "ABCD12345"


def test_parse_statement_wrapped_title_new_layout_and_year_rollover():
    st = it.parse_statement(STATEMENT_B_DEC)
    assert rental.listing_key(st["title"]) == "apartment b studio at contoh city"
    assert st["reimbursements"] == 500_000          # IPL reimbursement, not rent
    assert st["lines"][-1]["kind"] == "insurance"
    assert st["paid_date"] == "2031-01-10"


def test_parse_statement_rejects_totals_that_dont_add_up():
    broken = STATEMENT_A_AUG.replace("Total Pendapatan 4,150,000", "Total Pendapatan 4,160,000")
    with pytest.raises(it.ParseError):
        it.parse_statement(broken)
    broken = STATEMENT_A_AUG.replace("Jumlah Transfer 3,806,500", "Jumlah Transfer 3,900,000")
    with pytest.raises(it.ParseError):
        it.parse_statement(broken)


def test_unpaid_statement_has_no_paid_date():
    text = STATEMENT_A_AUG.split("Paid 14 Sep")[0]
    st = it.parse_statement(text)
    assert st["paid_date"] is None and st["paid_amount"] is None


def test_parse_booking_report_allows_rounding_only():
    rep = it.parse_booking_report(BOOKINGS_A)
    assert [b["check_in"] for b in rep["bookings"]] == ["2030-07-29", "2030-08-10"]
    assert rep["bookings"][1]["no_show"] is True
    with pytest.raises(it.ParseError):
        it.parse_booking_report(BOOKINGS_A.replace("1,750,000", "1,900,000"))


def test_kind_of_files():
    assert it.kind_of("x-monthly-statement-of-08-2030.pdf", "") == "statement"
    assert it.kind_of("x-monthly-booking-of-08-2030.pdf", "") == "booking"
    assert it.kind_of("x-bill-statement-of-08-2030.pdf", "") == "bill"
    assert it.kind_of("other.pdf", "Utilities Consumption\n...") == "bill"


def test_listing_key_matches_wrapped_variants():
    k = rental.listing_key
    assert k("Apartment A Studio at Contoh City By") == k("Apartment A Studio at Contoh City By Travelio")
    assert k("Apartment A Studio at Contoh City Travelio") == "apartment a studio at contoh city"
    assert rental.display_name("Apartment A Studio at Contoh City By Travelio") == \
        "Apartment A Studio at Contoh City"


# --------------------------------------------------------------------------
# Classification of the bank-side payout
# --------------------------------------------------------------------------

def test_rental_payout_is_a_transfer_only_when_tracked():
    assert is_rental_payout(PAYOUT_LINE)
    assert not is_rental_payout("BI-FAST DB / TRANSFER KE 014 HORIZON INTERNUSA")  # paying them
    assert not is_rental_payout(PAYOUT_LINE.replace("HORIZON INTERNUSA", "PT CONTOH KLIEN"))
    assert is_transfer(PAYOUT_LINE, "bank", Context(tracks_rental=True))
    assert not is_transfer(PAYOUT_LINE, "bank", Context(tracks_rental=False))


def test_load_context_tracks_rental_after_first_property(conn):
    assert load_context(conn).tracks_rental is False
    rental.get_or_create_property(conn, "Apartment A Studio By Travelio")
    assert load_context(conn).tracks_rental is True


# --------------------------------------------------------------------------
# Storing and counting once
# --------------------------------------------------------------------------

def _bank(conn, name="Bank Contoh"):
    return conn.execute("INSERT INTO accounts (name, type, starting_balance) VALUES (?, 'bank', 0)",
                        (name,)).lastrowid


def _ledger_net(conn, pid, month):
    return conn.execute(
        "SELECT SUM(CASE type WHEN 'income' THEN amount ELSE -amount END) FROM transactions "
        "WHERE external_ref LIKE ?", (f"rental:{pid}:{month}:%",)).fetchone()[0]


def test_store_statement_posts_ledger_equal_to_payout(conn):
    st = it.parse_statement(STATEMENT_A_AUG)
    pid, created = rental.get_or_create_property(conn, st["title"])
    assert created
    assert rental.store_statement(conn, pid, st) == "inserted"
    assert _ledger_net(conn, pid, "2030-08") == NET_A_AUG
    rent = conn.execute("SELECT amount, date FROM transactions WHERE external_ref=?",
                        (f"rental:{pid}:2030-08:rent",)).fetchone()
    assert rent == (4_600_000, "2030-08-31")         # rent before commission
    # Asset + operator account were created; asset value is unknown (0).
    assert conn.execute("SELECT name, type, current_est_value FROM assets").fetchone() == \
        ("Apartment A Studio at Contoh City", "property", 0)
    assert conn.execute("SELECT type FROM accounts WHERE name='Travelio'").fetchone() == ("other",)


def test_redownload_replaces_but_paid_version_wins(conn):
    paid = it.parse_statement(STATEMENT_A_AUG)
    unpaid = it.parse_statement(STATEMENT_A_AUG.split("Paid 14 Sep")[0])
    pid, _ = rental.get_or_create_property(conn, paid["title"])
    assert rental.store_statement(conn, pid, unpaid) == "inserted"
    assert rental.store_statement(conn, pid, paid) == "replaced"
    assert rental.store_statement(conn, pid, unpaid) == "kept"
    assert conn.execute("SELECT COUNT(*), MAX(paid_date) FROM property_statements").fetchone() == \
        (1, "2030-09-14")
    assert _ledger_net(conn, pid, "2030-08") == NET_A_AUG    # not doubled


def test_payout_in_bank_is_retyped_and_balances_follow_the_money(conn):
    bank = _bank(conn)
    commit_transactions(conn, [
        ("2030-09-01", 25_000_000, "income", None, "KR OTOMATIS / GAJI PT CONTOH", bank, None, "sheet", None),
        ("2030-09-14", NET_A_AUG, "income", None, PAYOUT_LINE, bank, None, "sheet", None),
    ])
    st = it.parse_statement(STATEMENT_A_AUG)
    pid, _ = rental.get_or_create_property(conn, st["title"])
    rental.store_statement(conn, pid, st)
    res = rental.reconcile_payouts(conn)
    assert [(r["matched"], r["amount"]) for r in res] == [(True, NET_A_AUG)]
    assert conn.execute("SELECT type FROM transactions WHERE merchant=?", (PAYOUT_LINE,)).fetchone() == ("transfer",)
    assert rental.reconcile_payouts(conn) == []                 # idempotent

    # September: salary is actual income; the payout is not income again.
    assert gs.monthly_income(conn, "2030-09") == (25_000_000, "actual")
    # August: rental income from the statement only -> on top of the baseline.
    conn.execute("INSERT INTO family_profile (key, value) VALUES ('monthly_income_total', '20000000')")
    assert gs.monthly_income(conn, "2030-08") == (20_000_000 + 4_600_000 + 150_000, "baseline+rental")

    bal = gs.account_balances(conn)
    travelio = conn.execute("SELECT id FROM accounts WHERE name='Travelio'").fetchone()[0]
    assert bal[travelio] == 0                                    # paid out in full
    assert bal[bank] == 25_000_000 + NET_A_AUG                   # the cash arrived once
    # Before the payout date the operator still owes it.
    assert gs.account_balances(conn, "2030-08")[travelio] == NET_A_AUG


def test_rental_only_months_are_not_household_months(conn):
    bank = _bank(conn)
    commit_transactions(conn, [("2030-09-03", 50_000, "expense", None, "Warung", bank, None, "sheet", None)])
    st = it.parse_statement(STATEMENT_A_AUG)
    pid, _ = rental.get_or_create_property(conn, st["title"])
    rental.store_statement(conn, pid, st)
    assert gs.months_with_data(conn) == ["2030-09"]


# --------------------------------------------------------------------------
# Own costs, bookings, report
# --------------------------------------------------------------------------

def _setup_property(conn):
    st = it.parse_statement(STATEMENT_A_AUG)
    pid, _ = rental.get_or_create_property(conn, st["title"])
    rental.store_statement(conn, pid, st)
    rental.store_bookings(conn, pid, it.parse_booking_report(BOOKINGS_A)["bookings"])
    return pid


def test_rules_link_own_costs_and_report(conn):
    pid = _setup_property(conn)
    bank = _bank(conn)
    commit_transactions(conn, [
        ("2030-08-10", 400_000, "expense", None, "TRSF E-BANKING DB / IPL CONTOH CITY A", bank, None, "sheet", None),
        ("2030-08-11", 90_000, "expense", None, "Warung Sate", bank, None, "sheet", None),
    ])
    conn.execute("INSERT INTO property_cost_rules (pattern, property_id, kind) VALUES ('ipl contoh city a', ?, 'ipl')",
                 (pid,))
    assert rental.apply_rules(conn) == 1
    assert rental.apply_rules(conn) == 0                         # already linked
    asset = conn.execute("SELECT asset_id FROM properties WHERE id=?", (pid,)).fetchone()[0]
    conn.execute("UPDATE assets SET current_est_value=500000000 WHERE id=?", (asset,))
    conn.execute("INSERT INTO debts (name, current_balance, monthly_payment, linked_asset_id) "
                 "VALUES ('KPA Contoh', 100000000, 1000000, ?)", (asset,))

    [p] = rental.property_report(conn)
    aug = next(r for r in p["months"] if r["month"] == "2030-08")
    assert aug["net_payout"] == NET_A_AUG
    assert aug["own_costs"] == 400_000 and aug["own_costs_by_kind"] == {"ipl": 400_000}
    assert aug["net_income"] == NET_A_AUG - 400_000
    assert aug["cash_flow"] == NET_A_AUG - 400_000 - 1_000_000
    # Nights split across months: 29/07-02/08 has 1 night in August (the 1st), plus 3 no-show nights.
    assert (aug["nights"], aug["no_show_nights"]) == (4, 3)
    assert aug["occupancy"] == round(4 / 31, 4)
    assert aug["adr"] == round(4_600_000 / 4)
    assert p["ttm"]["net_income"] == NET_A_AUG - 400_000
    assert p["ttm"]["net_yield"] == round((NET_A_AUG - 400_000) / 500_000_000, 4)


def test_month_without_booking_report_has_unknown_occupancy(conn):
    st = it.parse_statement(STATEMENT_B_DEC)
    pid, _ = rental.get_or_create_property(conn, st["title"])
    rental.store_statement(conn, pid, st)
    [p] = rental.property_report(conn)
    assert p["months"][0]["nights"] is None and p["months"][0]["occupancy"] is None


def test_import_files_end_to_end(db_path, tmp_path, monkeypatch):
    texts = {"a-monthly-statement-of-08-2030.pdf": STATEMENT_A_AUG,
             "a-monthly-statement-of-08-2030-copy.pdf": STATEMENT_A_AUG.split("Paid 14 Sep")[0],
             "b-monthly-statement-of-12-2030.pdf": STATEMENT_B_DEC,
             "a-monthly-booking-of-08-2030.pdf": BOOKINGS_A,
             "a-bill-statement-of-08-2030.pdf": "Utilities Consumption\nNAMA TAMU (GUEST NAME) Tamu Contoh"}
    for i, name in enumerate(texts):
        (tmp_path / name).write_bytes(f"%PDF-fake-{i}".encode())
    monkeypatch.setattr(it, "pdf_text", lambda p: texts[p.name])
    conn = rental.connect(db_path)
    files = it.collect([tmp_path])

    dry = it.import_files(conn, files, commit=False, log=lambda *_: None)
    assert dry["statement"] == 3 and conn.execute("SELECT COUNT(*) FROM properties").fetchone()[0] == 0

    counts = it.import_files(conn, files, log=lambda *_: None)
    assert counts["bill_skipped"] == 1 and counts["error"] == 0 and counts["new_properties"] == 2
    assert conn.execute("SELECT COUNT(*), COUNT(paid_date) FROM property_statements").fetchone() == (2, 2)
    # Guest names never stored anywhere.
    dump = "\n".join(conn.iterdump())
    assert "Tamu Contoh" not in dump and "PEMILIK CONTOH" not in dump and "Tower A" not in dump

    again = it.import_files(conn, files, log=lambda *_: None)
    assert again["duplicate"] == 4 and again["statement"] == 0   # bills aren't recorded, so re-skipped
    conn.close()


# --------------------------------------------------------------------------
# Costs above income: nothing paid, the shortfall moves to the next statement
# --------------------------------------------------------------------------

STATEMENT_A_SHORTFALL = """AP Detail
Property Name : Apartment A Studio at Contoh City By Month : December 2030
Travelio
Bank : PT. BANK CONTOH TBK.
Pendapatan Pemasaran
Nomor Deskripsi Pendapatan Pemilik (Biaya Jasa) PPN
Reservasi
Total Pendapatan 0 0 0
Hutang
1 Hutang Atas Insurance 05/12/2030 -50,000 0 -5,500
2 Hutang Atas WO-ROTPM-0000000002- -100,000 0 -11,000
Ganti lampu kamar 11/12/2030
Subtotal -150,000 0 -16,500
Total Hutang -150,000 0 -16,500
Jumlah Transfer 0
Jumlah Transfer 0
*Total Pendapatan - PPn Travelio - Total Hutang - PPn Travelio
As of 31 Dec - Transferred to MS January 2031 -166,500
Net Balance 0
REMINDER!
"""


def _january(*costs):
    """A January 2031 statement with rent 1,000,000 and the given (amount, VAT) costs."""
    total, vat = sum(c[0] for c in costs), sum(c[1] for c in costs)
    items = "\n".join(f"{i} Hutang Atas Biaya {a:,} 0 {v:,}" for i, (a, v) in enumerate(costs, 1))
    return f"""AP Detail
Property Name : Apartment A Studio at Contoh City By Month : January 2031
Travelio
Nomor Deskripsi Pendapatan Pemilik (Biaya Jasa) PPN
1 Booking ID ABCD12345 1,000,000 0 0
Total Pendapatan 1,000,000 0 0
Hutang
{items}
Total Hutang {total:,} 0 {vat:,}
Jumlah Transfer {1_000_000 + total + vat:,}
"""


def test_shortfall_is_stored_as_negative_payout(conn):
    st = it.parse_statement(STATEMENT_A_SHORTFALL)
    assert st["net_payout"] == -166_500
    assert (st["paid_date"], st["paid_amount"]) == (None, None)
    pid, _ = rental.get_or_create_property(conn, st["title"])
    rental.store_statement(conn, pid, st)
    assert _ledger_net(conn, pid, "2030-12") == -166_500


@pytest.mark.parametrize("old, new", [
    ("January 2031 -166,500", "January 2031 -166,000"),    # another amount
    ("January 2031 -166,500", "February 2031 -166,500"),   # not the next month
    ("As of 31 Dec - Transferred to MS January 2031 -166,500\n", ""),
])
def test_zero_transfer_needs_a_matching_carry_forward(old, new):
    with pytest.raises(it.ParseError, match="Jumlah Transfer"):
        it.parse_statement(STATEMENT_A_SHORTFALL.replace(old, new))


@pytest.mark.parametrize("costs, error", [
    ([(-150_000, -16_500)], 1),                                       # one line for the shortfall
    ([(-50_000, -5_500), (-100_000, -11_000), (-10_000, -1_100)], 1),  # every line repeated
    ([(-50_000, -5_500), (-10_000, -1_100)], 0),                      # only the monthly insurance
])
@pytest.mark.parametrize("together", [True, False])
def test_next_statement_cannot_count_the_shortfall_twice(
        db_path, tmp_path, monkeypatch, costs, error, together):
    texts = {"dec.pdf": STATEMENT_A_SHORTFALL, "jan.pdf": _january(*costs)}
    for name in texts:
        (tmp_path / name).write_bytes(name.encode())
    monkeypatch.setattr(it, "pdf_text", lambda p: texts[p.name])
    conn = rental.connect(db_path)
    log = []
    batches = [["dec.pdf", "jan.pdf"]] if together else [["dec.pdf"], ["jan.pdf"]]
    for names in batches:
        counts = it.import_files(conn, [tmp_path / n for n in names], log=log.append)
    assert counts["error"] == error
    assert bool(log) == bool(error) and all("2030-12" in line for line in log)
    assert conn.execute("SELECT COUNT(*) FROM property_statements").fetchone()[0] == 2 - error
    conn.close()


# --------------------------------------------------------------------------
# CLIs and dashboard
# --------------------------------------------------------------------------

def test_setup_asset_commands_and_debt_link(db_path, capsys):
    setup.main(["--db", str(db_path), "asset", "add", "Apartment A", "--value", "650jt",
                "--acquired", "500jt", "--acquired-date", "2020-01-15"])
    setup.main(["--db", str(db_path), "asset", "set", "Apartment A", "--value", "700jt"])
    setup.main(["--db", str(db_path), "debt", "add", "KPA Contoh", "--balance", "200jt",
                "--payment", "3jt", "--asset", "Apartment A"])
    setup.main(["--db", str(db_path), "asset", "list"])
    assert "700,000,000" in capsys.readouterr().out
    c = rental.connect(db_path)
    assert c.execute("SELECT a.name FROM debts d JOIN assets a ON a.id=d.linked_asset_id").fetchone() == ("Apartment A",)
    c.close()
    with pytest.raises(setup.SetupError):
        setup.main(["--db", str(db_path), "asset", "add", "Apartment A", "--value", "1jt"])


def test_rental_cli_tag_and_report(db_path, capsys):
    c = rental.connect(db_path)
    _setup_property(c)
    bank = _bank(c)
    commit_transactions(c, [("2030-08-20", 1_200_000, "expense", None, "PBB 2030", bank, None, "sheet", None)])
    tid = c.execute("SELECT id FROM transactions WHERE merchant='PBB 2030'").fetchone()[0]
    c.commit()
    c.close()
    rental.main(["--db", str(db_path), "tag", str(tid), "--property", "Apartment A", "--kind", "pbb"])
    rental.main(["--db", str(db_path), "report"])
    out = capsys.readouterr().out
    assert "Apartment A Studio at Contoh City" in out and f"{NET_A_AUG - 1_200_000:,}" in out
    with pytest.raises(rental.RentalError):
        rental.main(["--db", str(db_path), "tag", str(tid), "--property", "Nowhere", "--kind", "pbb"])


def test_dashboard_properties_endpoint(db_path):
    c = rental.connect(db_path)
    _setup_property(c)
    c.commit()
    c.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    ro = dashboard.connect_ro(db_path)
    srv = ThreadingHTTPServer(("127.0.0.1", port), dashboard.make_handler(ro, port))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        h = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h.request("GET", "/api/properties", headers={"Host": f"127.0.0.1:{port}"})
        data = json.loads(h.getresponse().read())
        [p] = data["properties"]
        assert p["months"][0]["net_payout"] == NET_A_AUG
    finally:
        srv.shutdown()
        srv.server_close()
