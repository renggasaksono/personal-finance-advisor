"""recurring.py: schedule dates, detection from the ledger, and the CLI.
All data is synthetic."""
from datetime import date

import pytest

import recurring as rc
from setup import SetupError

MONTHS = [f"2026-{m:02d}" for m in range(1, 9)]          # Jan..Aug


def _setup(conn):
    conn.executescript("""
        INSERT INTO accounts (id, name, type) VALUES
            (1, 'Bank A', 'bank'), (2, 'Card A', 'credit'), (3, 'Bank B', 'bank');
        INSERT INTO categories (id, name, type) VALUES
            (1, 'Utilities', 'fixed'), (2, 'Groceries', 'variable'),
            (3, 'Bank Fees & Interest', 'irregular'), (4, 'Shopping', 'variable'),
            (5, 'Subscriptions/Software', 'fixed');
        INSERT INTO debts (id, name, current_balance) VALUES (1, 'Car loan', 9000000);
    """)


def _txn(conn, d, amount, merchant, account=1, ttype="expense", cat=None):
    conn.execute("INSERT INTO transactions (date, amount, type, merchant, account_id, "
                 "category_id) VALUES (?,?,?,?,?,?)", (d, amount, ttype, merchant, account, cat))


@pytest.fixture
def ledger(conn):
    _setup(conn)
    for i, m in enumerate(MONTHS):
        # Electricity: varying reference numbers, amount drifts a little, ~16th.
        _txn(conn, f"{m}-{15 + i % 2}", 1_000_000 + i * 20_000,
             f"PAY UTILITY / {i:02d}{m[5:]}/REF{i}", cat=1)
        # Salary on the 1st and 15th.
        _txn(conn, f"{m}-01", 10_000_000, "PAYROLL CREDIT EXAMPLE CO", ttype="income")
        _txn(conn, f"{m}-15", 10_000_000, "PAYROLL CREDIT EXAMPLE CO", ttype="income")
        # Streaming on the card, fixed.
        _txn(conn, f"{m}-11", 65_000, "STREAMFLIX SG", account=2, cat=5)
        # Groceries: repeats but varies, variable category -> not a schedule.
        _txn(conn, f"{m}-0{3 + i % 5}", 300_000 + i * 45_000, "SUPERMART BSD", cat=2)
        # Card interest: a fee, never suggested.
        _txn(conn, f"{m}-03", 150_000 + i * 1000, "INTEREST CHARGE", account=2, cat=3)
        # Many a month: everyday spending.
        for d in ("05", "12", "19", "26"):
            _txn(conn, f"{m}-{d}", 100_000, "COFFEE KIOSK", cat=4)
        # Own-account transfer: left out unless --transfers.
        _txn(conn, f"{m}-20", 2_000_000, "TRANSFER TO SAVINGS", ttype="transfer")
        # Card bill paid from the bank: a transfer, but it pays a card.
        _txn(conn, f"{m}-18", 1_500_000, "KARTU KREDIT PAYMENT CARD A", ttype="transfer")
    # Gym membership that stopped after April.
    for m in MONTHS[:4]:
        _txn(conn, f"{m}-07", 400_000, "GYM MEMBERSHIP", account=3, cat=1)
    _txn(conn, "2026-08-28", 1, "LATEST ROW", account=3)
    # Instalment plan 3..8 of 12, on the card.
    for i, m in enumerate(MONTHS[2:], start=3):
        _txn(conn, f"{m}-24", 250_000, f"CICILAN KE {i:02d} DARI 12, GADGET STORE",
             account=2, cat=4)
    conn.commit()
    return conn


def _by(found, needle):
    hits = [c for c in found if needle.lower() in c.merchant.lower()]
    assert len(hits) == 1, [c.merchant for c in found]
    return hits[0]


# --------------------------------------------------------------------------
# dates
# --------------------------------------------------------------------------

def test_occurrences_clamp_month_end():
    item = {"frequency": "monthly", "due_day": 31}
    got = rc.occurrences(item, date(2026, 1, 1), date(2026, 4, 30))
    assert got == [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]


def test_occurrences_semimonthly_and_bounds():
    item = {"frequency": "semimonthly", "due_day": 1, "due_day2": 15,
            "start_date": "2026-01-15", "end_date": "2026-03-01"}
    got = rc.occurrences(item, date(2026, 1, 1), date(2026, 12, 31))
    assert got == [date(2026, 1, 15), date(2026, 2, 1), date(2026, 2, 15), date(2026, 3, 1)]


def test_occurrences_quarterly_and_yearly_follow_start():
    q = {"frequency": "quarterly", "due_day": 10, "start_date": "2026-02-10"}
    assert rc.occurrences(q, date(2026, 1, 1), date(2026, 12, 31)) == [
        date(2026, 2, 10), date(2026, 5, 10), date(2026, 8, 10), date(2026, 11, 10)]
    y = {"frequency": "yearly", "due_day": 5, "start_date": "2025-03-05"}
    assert rc.occurrences(y, date(2026, 1, 1), date(2027, 12, 31)) == [
        date(2026, 3, 5), date(2027, 3, 5)]


def test_next_due_and_end_after():
    item = {"frequency": "monthly", "due_day": 25}
    assert rc.next_due(item, date(2026, 12, 6)) == date(2026, 12, 25)
    assert rc.next_due(item, date(2026, 12, 25)) == date(2026, 12, 25)
    # 3 payments left, the next on 25 Dec: the last is 25 Feb.
    assert rc.end_after(item, date(2026, 12, 6), 3) == date(2027, 2, 25)
    assert rc.next_due({**item, "end_date": "2026-11-25"}, date(2026, 12, 6)) is None


def test_typical_day_wraps_month_end():
    day, spread = rc.typical_day([29, 30, 1, 30])
    assert day == 30 and spread <= 1


def test_matches_ignores_numbers_case_and_punctuation():
    assert rc.matches("pay utility", "PAY UTILITY / 0301/REF2")
    assert rc.matches("Cicilan ke dari", "CICILAN KE 03 DARI 12, GADGET")
    assert not rc.matches("pay utility", "PAYROLL")
    assert not rc.matches("", "anything")


# --------------------------------------------------------------------------
# detect
# --------------------------------------------------------------------------

def test_detect_finds_schedules(ledger):
    found = rc.detect(ledger, since="2026-01-01")
    util = _by(found, "PAY UTILITY")
    assert (util.kind, util.mode, util.months) == ("bill", "average", 8)
    assert util.day in (15, 16) and util.spread <= 1
    assert util.pattern == "pay utility"

    salary = _by(found, "PAYROLL")
    assert (salary.kind, salary.frequency, salary.day, salary.day2) == (
        "income", "semimonthly", 1, 15)
    assert salary.amount == 10_000_000 and salary.mode == "fixed"

    stream = _by(found, "STREAMFLIX")
    assert (stream.kind, stream.account, stream.day) == ("subscription", "Card A", 11)

    card = _by(found, "KARTU KREDIT")
    assert card.kind == "card_bill"


def test_detect_skips_noise(ledger):
    merchants = " ".join(c.merchant for c in rc.detect(ledger, since="2026-01-01"))
    for noise in ("SUPERMART", "INTEREST", "COFFEE", "TRANSFER TO SAVINGS", "GYM"):
        assert noise not in merchants


def test_detect_transfers_flag(ledger):
    found = rc.detect(ledger, since="2026-01-01", transfers=True)
    assert _by(found, "TRANSFER TO SAVINGS").kind == "transfer"


def test_detect_stopped(ledger):
    gym = _by(rc.detect(ledger, since="2026-01-01", include_stopped=True), "GYM")
    assert gym.stopped and gym.last == "2026-04-07"


def test_detect_instalment_end_date(ledger):
    plan = _by(rc.detect(ledger, since="2026-01-01"), "CICILAN")
    assert plan.kind == "loan"
    assert plan.instalment == (8, 12)
    assert plan.end_date == "2026-12-24"
    assert "--end 2026-12-24" in plan.add_command()


def test_detect_hides_tracked_items(ledger, db_path):
    rc.main(["--db", str(db_path), "add", "Power", "--kind", "bill", "--account", "Bank A",
             "--day", "16", "--amount", "1.1jt", "--mode", "average",
             "--pattern", "pay utility"])
    found = rc.detect(ledger, since="2026-01-01")
    assert "PAY UTILITY" not in " ".join(c.merchant for c in found)
    shown = rc.detect(ledger, since="2026-01-01", include_tracked=True)
    assert _by(shown, "PAY UTILITY").tracked == "Power"


def test_detect_cmd_prints_add_commands(ledger, db_path, capsys):
    rc.main(["--db", str(db_path), "detect", "--since", "2026-01-01"])
    out = capsys.readouterr().out
    assert "scripts/recurring.py add" in out
    assert "--frequency semimonthly --day2 15" in out


def test_detect_empty_db(conn):
    assert rc.detect(conn) == []


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _run(db_path, *argv):
    rc.main(["--db", str(db_path), *argv])


def _item(conn, name):
    conn.row_factory = __import__("sqlite3").Row
    row = conn.execute("SELECT * FROM recurring_items WHERE name=?", (name,)).fetchone()
    conn.row_factory = None
    return row


def test_add_list_set_remove(conn, db_path, capsys, monkeypatch):
    _setup(conn)
    conn.commit()
    monkeypatch.setattr(rc, "date", type("D", (date,), {"today": staticmethod(
        lambda: date(2026, 12, 6))}))
    _run(db_path, "add", "Car loan", "--kind", "loan", "--account", "Bank A", "--day", "25",
         "--amount", "1,5jt", "--remaining", "3", "--debt", "Car loan")
    assert "next due 2026-12-25, last 2027-02-25" in capsys.readouterr().out
    row = _item(conn, "Car loan")
    assert (row["amount"], row["end_date"], row["debt_id"]) == (1_500_000, "2027-02-25", 1)

    _run(db_path, "add", "Salary", "--kind", "income", "--account", "Bank A",
         "--frequency", "semimonthly", "--day", "1", "--day2", "15", "--amount", "10jt")
    _run(db_path, "add", "Streaming", "--kind", "subscription", "--account", "Card A",
         "--day", "11", "--amount", "65rb", "--category", "Subscriptions/Software")
    capsys.readouterr()

    _run(db_path, "list")
    out = capsys.readouterr().out
    assert "2026-12-15" in out and "2026-12-11" in out
    assert "income 20,000,000" in out
    assert "paid from bank/e-wallet 1,500,000" in out
    assert "charged to cards 65,000" in out

    # A card bill recorded on the card itself (paid from an untracked account) is
    # still cash out, not a charge to the card.
    _run(db_path, "add", "Card A bill", "--kind", "card_bill", "--account", "Card A",
         "--day", "1", "--amount", "2jt", "--mode", "average")
    capsys.readouterr()
    _run(db_path, "list")
    out = capsys.readouterr().out
    assert "paid from bank/e-wallet 3,500,000" in out
    assert "charged to cards 65,000" in out
    _run(db_path, "remove", "Card A bill")

    _run(db_path, "set", "Streaming", "--amount", "70rb", "--inactive")
    row = _item(conn, "Streaming")
    assert (row["amount"], row["active"]) == (70_000, 0)
    capsys.readouterr()
    _run(db_path, "list")
    assert "Streaming" not in capsys.readouterr().out
    _run(db_path, "list", "--all")
    assert "inactive" in capsys.readouterr().out

    _run(db_path, "remove", "Streaming")
    assert _item(conn, "Streaming") is None


@pytest.mark.parametrize("argv,msg", [
    (["--frequency", "semimonthly", "--day", "1", "--amount", "1jt"], "--day2"),
    (["--frequency", "yearly", "--day", "1", "--amount", "1jt"], "--start"),
    (["--day", "1", "--day2", "15", "--amount", "1jt"], "only for"),
    (["--day", "1"], "--amount"),
    (["--day", "32", "--amount", "1jt"], "1-31"),
    (["--day", "1", "--amount", "1jt", "--end", "2027-01-01", "--remaining", "2"], "not both"),
])
def test_add_rejects_bad_input(conn, db_path, argv, msg):
    _setup(conn)
    conn.commit()
    with pytest.raises(SetupError, match=msg):
        _run(db_path, "add", "X", "--kind", "bill", "--account", "Bank A", *argv)


def test_add_statement_mode_needs_no_amount(conn, db_path):
    _setup(conn)
    conn.commit()
    _run(db_path, "add", "Card A bill", "--kind", "card_bill", "--account", "Bank A",
         "--day", "18", "--mode", "statement")
    assert _item(conn, "Card A bill")["amount"] is None


def test_add_duplicate_and_unknown(conn, db_path):
    _setup(conn)
    conn.commit()
    _run(db_path, "add", "X", "--kind", "bill", "--day", "1", "--amount", "1jt")
    with pytest.raises(SetupError, match="already exists"):
        _run(db_path, "add", "x", "--kind", "bill", "--day", "1", "--amount", "1jt")
    with pytest.raises(SetupError, match="No recurring item"):
        _run(db_path, "set", "nope", "--amount", "1jt")
    with pytest.raises(SetupError, match="No account"):
        _run(db_path, "add", "Y", "--kind", "bill", "--day", "1", "--amount", "1jt",
             "--account", "Nope")


def test_needs_migration(tmp_path):
    import init_db
    path = tmp_path / "old.db"
    c = init_db.connect(path)
    init_db.create_schema(c)
    c.execute("DROP TABLE recurring_items")
    c.commit()
    c.close()
    with pytest.raises(SetupError, match="migrate.py"):
        _run(path, "list")
