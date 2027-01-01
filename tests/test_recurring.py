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


# --------------------------------------------------------------------------
# card bills follow the imported statements
# --------------------------------------------------------------------------

def _bill_setup(conn):
    _setup(conn)
    conn.execute("INSERT INTO debts (id, name, current_balance) VALUES (2, 'Card A', 5000000)")
    conn.executemany(
        "INSERT INTO statements (file_hash, account_id, statement_date, due_date, "
        "balance_due, minimum_payment) VALUES (?,?,?,?,?,?)",
        [("h1", 2, "2026-10-22", "2026-11-08", 4_000_000, 200_000),
         ("h2", 2, "2026-11-22", "2026-12-08", 4_500_000, 225_000)])
    conn.commit()


def _bill_item(conn, **kw):
    item = {"kind": "card_bill", "account_id": 1, "debt_id": 2, "amount": 1_000_000,
            "amount_mode": "average", "frequency": "monthly", "due_day": 12}
    item.update(kw)
    return item


def test_card_account_from_account_or_debt(conn):
    _bill_setup(conn)
    assert rc.card_account_id(conn, _bill_item(conn)) == 2                  # via debt name
    assert rc.card_account_id(conn, _bill_item(conn, account_id=2, debt_id=None)) == 2
    assert rc.card_account_id(conn, _bill_item(conn, debt_id=None)) is None   # bank, no debt


def test_due_for_uses_latest_statement(conn):
    _bill_setup(conn)
    due = rc.due_for(conn, _bill_item(conn), date(2026, 12, 6))
    assert (due.date, due.amount, due.source) == (date(2026, 12, 8), 1_000_000, "statement")
    due = rc.due_for(conn, _bill_item(conn, amount_mode="statement"), date(2026, 12, 6))
    assert due.amount == 225_000                                            # the minimum


def test_due_for_estimates_after_the_due_date(conn):
    _bill_setup(conn)
    due = rc.due_for(conn, _bill_item(conn), date(2026, 12, 20))
    assert (due.date, due.source) == (date(2027, 1, 8), "estimated")       # statement's day


def test_due_for_without_statement_uses_schedule(conn):
    _bill_setup(conn)
    due = rc.due_for(conn, _bill_item(conn, debt_id=None), date(2026, 12, 6))
    assert (due.date, due.amount, due.source) == (date(2026, 12, 12), 1_000_000, "schedule")
    other = {"kind": "bill", "frequency": "monthly", "due_day": 3, "amount": 5}
    assert rc.due_for(conn, other, date(2026, 12, 6)).date == date(2027, 1, 3)


def test_list_shows_statement_and_hints(conn, db_path, capsys, monkeypatch):
    _bill_setup(conn)
    monkeypatch.setattr(rc, "date", type("D", (date,), {"today": staticmethod(
        lambda: date(2026, 12, 6))}))
    _run(db_path, "add", "Card A bill", "--kind", "card_bill", "--account", "Bank A",
         "--day", "12", "--amount", "150rb", "--mode", "average", "--debt", "Card A")
    capsys.readouterr()
    _run(db_path, "list")
    out = capsys.readouterr().out
    assert "2026-12-08 (stmt)" in out
    assert "statement closed 2026-11-22, due 2026-12-08, balance 4,500,000" in out
    assert "--day 8" in out                         # item day disagrees with statement
    assert "below the minimum" in out               # 150k planned, 225k minimum
    assert "--balance 4500000" in out               # debts row is stale


def test_migrate_adds_bill_columns(tmp_path, monkeypatch):
    import init_db
    import migrate
    path = tmp_path / "old.db"
    c = init_db.connect(path)
    init_db.create_schema(c)
    # The statements table as it was before the bill columns (built directly:
    # older SQLite can't DROP COLUMN from a table whose SQL has comments).
    c.executescript("""
        DROP TABLE statements;
        CREATE TABLE statements (
            id INTEGER PRIMARY KEY, file_hash TEXT NOT NULL UNIQUE, file_name TEXT,
            source_type TEXT, account_id INTEGER REFERENCES accounts(id),
            period_start TEXT, period_end TEXT, row_count INTEGER,
            ingested_at TEXT NOT NULL DEFAULT (datetime('now')));
    """)
    c.commit()
    c.close()
    monkeypatch.setattr("sys.argv", ["migrate.py", "--db", str(path)])
    migrate.main()
    c = init_db.connect(path)
    cols = {r[1] for r in c.execute("PRAGMA table_info(statements)")}
    c.close()
    assert {"statement_date", "due_date", "balance_due", "minimum_payment"} <= cols


# --------------------------------------------------------------------------
# check and upcoming
# --------------------------------------------------------------------------

def _sched(conn, name, **kw):
    item = {"name": name, "kind": "bill", "account_id": 1, "amount": 1_000_000,
            "amount_mode": "fixed", "frequency": "monthly", "due_day": 10,
            "match_pattern": None}
    item.update(kw)
    cols = list(item)
    conn.execute(f"INSERT INTO recurring_items ({', '.join(cols)}) VALUES "
                 f"({', '.join('?' * len(cols))})", list(item.values()))
    conn.commit()
    conn.row_factory = __import__("sqlite3").Row
    row = conn.execute("SELECT * FROM recurring_items WHERE name=?", (name,)).fetchone()
    conn.row_factory = None
    return row


def test_windows_split_between_dues():
    w = rc._windows([date(2026, 1, 10), date(2026, 2, 10), date(2026, 3, 10)])
    assert w[0] == (date(2025, 12, 26), date(2026, 1, 25))
    assert w[1] == (date(2026, 1, 26), date(2026, 2, 23))
    assert w[2][1] == date(2026, 3, 25)


def test_payment_status_ok_late_missed_amount(conn):
    _setup(conn)
    _txn(conn, "2026-01-09", 1_000_000, "POWER CO 0101")              # on time
    _txn(conn, "2026-02-14", 1_000_000, "POWER CO 0202")              # 4 days late
    # March: nothing                                                   # missed
    _txn(conn, "2026-04-10", 1_400_000, "POWER CO 0404")              # too much
    _txn(conn, "2026-04-30", 5, "OTHER")                              # data reaches May
    item = _sched(conn, "Power", match_pattern="power co")
    got = [(p.due, p.status, p.days_late)
           for p in rc.payment_status(conn, item, date(2026, 1, 1), date(2026, 5, 31))]
    assert got == [(date(2026, 1, 10), "ok", 0), (date(2026, 2, 10), "late", 4),
                   (date(2026, 3, 10), "missed", 0), (date(2026, 4, 10), "high", 0),
                   (date(2026, 5, 10), "pending", 0)]


def test_payment_status_sums_split_rows_and_other_accounts(conn):
    _setup(conn)
    # A loan posted as principal + interest rows is one payment.
    _txn(conn, "2026-01-29", 600_000, "Principal LN Pay.", ttype="transfer")
    _txn(conn, "2026-01-29", 400_000, "Interest LN Pay.", ttype="transfer")
    # February paid from another account.
    _txn(conn, "2026-02-28", 1_000_000, "Principal LN Pay.", account=3, ttype="transfer")
    item = _sched(conn, "Mortgage", kind="loan", due_day=29, match_pattern="ln pay")
    pays = rc.payment_status(conn, item, date(2026, 1, 1), date(2026, 2, 28))
    assert [(p.status, p.paid, p.paid_from) for p in pays] == [
        ("ok", 1_000_000, None), ("ok", 1_000_000, "Bank B")]


def test_card_bill_checked_on_card_against_statement_minimum(conn):
    _bill_setup(conn)          # statements due 2026-11-08 (min 200k), 2026-12-08 (225k)
    _txn(conn, "2026-11-11", 300_000, "PAYMENT THANK YOU", account=2, ttype="transfer")
    _txn(conn, "2026-12-05", 100_000, "PAYMENT THANK YOU", account=2, ttype="transfer")
    _txn(conn, "2026-12-20", 1, "LATEST", account=2)
    item = _sched(conn, "Card A bill", kind="card_bill", debt_id=2, due_day=8,
                  amount_mode="statement", amount=None)
    pays = rc.payment_status(conn, item, date(2026, 11, 1), date(2026, 12, 31))
    assert [(p.due, p.status, p.days_late, p.minimum) for p in pays] == [
        (date(2026, 11, 8), "late", 3, True), (date(2026, 12, 8), "low", 0, True)]


def test_card_bill_falls_back_to_bank_side(conn):
    _bill_setup(conn)
    _txn(conn, "2026-11-01", 1, "OLDER", account=2)      # card ledger ends before the due
    _txn(conn, "2026-12-07", 300_000, "KARTU KREDIT CARD A", ttype="transfer")
    item = _sched(conn, "Card A bill", kind="card_bill", debt_id=2, due_day=8,
                  match_pattern="kartu kredit card a")
    pays = rc.payment_status(conn, item, date(2026, 12, 1), date(2026, 12, 31))
    assert [(p.status, p.paid, p.paid_from) for p in pays] == [("ok", 300_000, None)]


def test_check_cmd_output(conn, db_path, capsys, monkeypatch):
    _setup(conn)
    _txn(conn, "2026-11-14", 1_000_000, "POWER CO 1111")
    _txn(conn, "2026-12-05", 5, "OTHER")
    _sched(conn, "Power", match_pattern="power co")
    _sched(conn, "Rent", due_day=1)                       # no pattern
    monkeypatch.setattr(rc, "date", type("D", (date,), {"today": staticmethod(
        lambda: date(2026, 12, 6))}))
    _run(db_path, "check", "--months", "1")
    out = capsys.readouterr().out
    assert "late 4d" in out
    assert "Power: due 2026-11-10, expected 1,000,000, paid 1,000,000 on 2026-11-14 " \
           "(4 days late)" in out
    assert "Not checked (no --pattern): Rent" in out


def test_upcoming_balances_transfers_and_cards(conn, db_path, capsys, monkeypatch):
    _setup(conn)
    conn.execute("UPDATE accounts SET starting_balance = 500000 WHERE id = 3")
    _txn(conn, "2026-12-03", 2_000_000, "OPENING", ttype="income")   # Bank A: 2.0M, Dec 3
    _txn(conn, "2026-12-03", 1, "X", account=3, ttype="income")
    _sched(conn, "Salary", kind="income", amount=5_000_000, due_day=15)
    _sched(conn, "Power", amount=1_500_000, due_day=10)
    _sched(conn, "Top up B", kind="transfer", amount=1_000_000, due_day=12, to_account_id=3)
    _sched(conn, "Mortgage", kind="loan", account_id=3, amount=2_000_000, due_day=20)
    _sched(conn, "Streaming", kind="subscription", account_id=2, amount=65_000, due_day=11)
    monkeypatch.setattr(rc, "date", type("D", (date,), {"today": staticmethod(
        lambda: date(2026, 12, 6))}))
    _run(db_path, "upcoming", "--days", "20")
    out = capsys.readouterr().out
    assert "Bank A -> Bank B" in out
    assert "on the card; paid with its bill" in out
    assert "BELOW ZERO" in out                    # Bank B: 0.5M + 1M - 2M
    lines = {l.split()[0] + " " + l.split()[1]: l for l in out.splitlines()
             if l.startswith("Bank ")}
    # Bank A: 2M - 1.5M (10th) - 1M (12th) = -0.5M before salary on the 15th.
    assert "4,500,000" in lines["Bank A"] and "-500,000 on 2026-12-12" in lines["Bank A"]
    assert "SHORT" in lines["Bank B"]
    assert "Not in any balance: 65,000 on the card" in out


def test_upcoming_untracked_payment_is_money_out(conn, db_path, capsys):
    _setup(conn)
    _sched(conn, "Loan", kind="loan", account_id=None, amount=750_000)
    _sched(conn, "Streaming", kind="subscription", account_id=2, amount=65_000)
    _run(db_path, "upcoming")
    out = capsys.readouterr().out
    assert "-750,000" in out and "-65,000" in out and "+" not in out


def test_transfer_needs_kind_transfer(conn, db_path):
    _setup(conn)
    conn.commit()
    with pytest.raises(SetupError, match="only for --kind transfer"):
        _run(db_path, "add", "X", "--kind", "bill", "--account", "Bank A", "--to", "Bank B",
             "--day", "1", "--amount", "1jt")
    with pytest.raises(SetupError, match="same account"):
        _run(db_path, "add", "X", "--kind", "transfer", "--account", "Bank A",
             "--to", "Bank A", "--day", "1", "--amount", "1jt")
    _run(db_path, "add", "X", "--kind", "transfer", "--account", "Bank A", "--to", "Bank B",
         "--day", "1", "--amount", "1jt")
    assert _item(conn, "X")["to_account_id"] == 3


def test_forecast_transfer_legs_follow_each_accounts_data(conn):
    """Bank A's data reaches Dec 3, Bank B's only Nov 20: a transfer on Nov 25
    is already in Bank A's balance but not yet in Bank B's."""
    _setup(conn)
    _txn(conn, "2026-12-03", 2_000_000, "OPENING", ttype="income")           # Bank A
    _txn(conn, "2026-11-20", 1_000_000, "OPENING", account=3, ttype="income")  # Bank B
    _sched(conn, "A to B", kind="transfer", amount=300_000, due_day=25, to_account_id=3)
    _sched(conn, "B to A", kind="transfer", account_id=3, amount=100_000, due_day=26,
           to_account_id=1)
    flows, balances, as_of = rc.forecast(conn, date(2026, 12, 6), 30)
    legs = {(f.item, f.date.isoformat()): (f.account_id, f.to_account_id, f.note)
            for f in flows}
    assert legs[("A to B", "2026-11-25")] == (None, 3, "already in Bank A's data")
    assert legs[("A to B", "2026-12-25")] == (1, 3, "")
    assert legs[("B to A", "2026-11-26")] == (3, None, "")   # Bank A already has it
    assert legs[("B to A", "2026-12-26")] == (3, 1, "")
    steps, summary = rc.simulate(flows, balances, as_of, date(2026, 12, 6))
    assert summary[3]["end"] == 1_000_000 + 2 * 300_000 - 2 * 100_000
    assert summary[1]["end"] == 2_000_000 - 300_000 + 100_000
    assert rc.off_balance(flows) == {}


# --------------------------------------------------------------------------
# stop / resume / skip
# --------------------------------------------------------------------------

def _dues(conn, name, start, end):
    return [d.isoformat() for d in rc.occurrences(rc._row(conn, name), start, end)]


def _do(conn, *argv, today):
    args = rc.build_parser().parse_args(list(argv))
    args.fn(conn, args, today)


Q1 = (date(2027, 1, 1), date(2027, 4, 30))


def test_stop_and_resume_keep_the_end_date(conn, capsys):
    _setup(conn)
    _sched(conn, "Loan", kind="loan", end_date="2027-04-10")
    _do(conn, "stop", "loan", "--from", "2027-02-01", today=date(2027, 1, 5))
    assert _dues(conn, "Loan", *Q1) == ["2027-01-10"]
    # Back from 20 March: February and March stay out, the plan's own end is kept.
    _do(conn, "resume", "Loan", "--from", "2027-03-20", today=date(2027, 3, 20))
    assert _dues(conn, "Loan", *Q1) == ["2027-01-10", "2027-04-10"]
    assert "next due 2027-04-10" in capsys.readouterr().out
    with pytest.raises(SetupError, match="isn't stopped"):
        _do(conn, "resume", "Loan", today=date(2027, 3, 20))


def test_stop_defaults_to_today_and_leaves_the_forecast(conn):
    _setup(conn)
    _sched(conn, "Salary", kind="income", frequency="semimonthly", due_day=1, due_day2=15)
    _txn(conn, "2026-12-30", 1, "X")
    today = date(2027, 1, 1)
    assert len(rc.forecast(conn, today, 30)[0]) == 2
    _do(conn, "stop", "Salary", today=today)
    assert rc.forecast(conn, today, 30)[0] == []
    assert rc.payment_list(conn, today, 30)["rows"] == []


def test_resume_reactivates_an_inactive_item(conn):
    _setup(conn)
    _sched(conn, "Gym", active=0)
    _do(conn, "resume", "Gym", today=date(2027, 1, 5))
    assert rc._row(conn, "Gym")["active"] == 1


def test_skip_next_then_undo(conn):
    _setup(conn)
    _sched(conn, "Phone")
    today = date(2027, 1, 5)
    _do(conn, "skip", "Phone", today=today)
    _do(conn, "skip", "Phone", "--on", "2027-03-10", today=today)
    assert _dues(conn, "Phone", *Q1) == ["2027-02-10", "2027-04-10"]
    _do(conn, "skip", "Phone", "--on", "2027-01-10", "--undo", today=today)
    assert _dues(conn, "Phone", *Q1) == ["2027-01-10", "2027-02-10", "2027-04-10"]
    _do(conn, "skip", "Phone", "--undo", today=today)
    assert len(_dues(conn, "Phone", *Q1)) == 4
    with pytest.raises(SetupError, match="isn't due on 2027-01-11"):
        _do(conn, "skip", "Phone", "--on", "2027-01-11", today=today)
    with pytest.raises(SetupError, match="no skipped payment"):
        _do(conn, "skip", "Phone", "--undo", today=today)


def test_skip_semimonthly_leaves_the_other_day(conn):
    _setup(conn)
    _sched(conn, "Salary", kind="income", frequency="semimonthly", due_day=1, due_day2=15)
    _do(conn, "skip", "Salary", today=date(2027, 1, 2))
    assert _dues(conn, "Salary", date(2027, 1, 1), date(2027, 1, 31)) == ["2027-01-01"]


def test_skipped_and_stopped_payments_are_not_missed(conn):
    _setup(conn)
    _sched(conn, "Power", match_pattern="pln power")
    _txn(conn, "2027-04-28", 1, "LATEST")
    _txn(conn, "2027-01-10", 1_000_000, "PLN POWER")
    _do(conn, "skip", "Power", "--on", "2027-02-10", today=date(2027, 1, 20))
    _do(conn, "stop", "Power", "--from", "2027-03-01", today=date(2027, 1, 20))
    pays = rc.payment_status(conn, rc._row(conn, "Power"), *Q1)
    assert [(p.due.isoformat(), p.status) for p in pays] == [("2027-01-10", "ok")]


def test_stop_and_skip_apply_to_card_statements(conn):
    _bill_setup(conn)
    item = dict(_bill_item(conn))
    due = rc.due_for(conn, item, date(2026, 1, 1)).date       # from the statement
    assert due is not None
    later = rc.due_for(conn, {**item, "skips": {due.isoformat()}}, due)
    assert later.date > due and later.source == "estimated"
    assert rc.due_for(conn, {**item, "stopped_from": due.isoformat()}, due).date is None


def test_list_names_stopped_items(conn, db_path, capsys):
    _setup(conn)
    _sched(conn, "Gym", stopped_from="2020-01-01")
    _sched(conn, "Phone")
    _run(db_path, "list")
    out = capsys.readouterr().out
    assert "Stopped ('resume' brings one back): Gym" in out and "Phone" in out


def _before_stop_and_skip(conn):
    """Put the schedule tables back to how they were before stop and skip (rebuilt:
    older SQLite can't DROP COLUMN from a table whose SQL has comments)."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='recurring_items'").fetchone()[0]
    sql = "\n".join(line.split("--")[0] for line in sql.splitlines())
    sql = sql.replace("stopped_from  TEXT", "").rstrip().rstrip(")").rstrip().rstrip(",") + ")"
    rows = conn.execute("SELECT * FROM recurring_items").fetchall()
    conn.execute("DROP TABLE recurring_skips")
    conn.execute("DROP TABLE recurring_items")
    conn.execute(sql)
    for r in rows:
        conn.execute(f"INSERT INTO recurring_items VALUES ({','.join('?' * (len(r) - 1))})", r[:-1])
    conn.commit()


def test_migrate_adds_stop_and_skip(conn, db_path, monkeypatch):
    import migrate
    _setup(conn)
    _sched(conn, "Phone")
    _before_stop_and_skip(conn)
    with pytest.raises(SetupError, match="migrate.py"):
        _run(db_path, "stop", "Phone")
    monkeypatch.setattr("sys.argv", ["migrate.py", "--db", str(db_path)])
    migrate.main()
    _run(db_path, "stop", "Phone")
    _run(db_path, "remove", "Phone")
