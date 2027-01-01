# Notes for agents working on this repo

Privacy-first personal finance advisor for an Indonesian household. Python + a
local SQLite ledger. Read `README.md` (user workflow) and `docs/PLANNING.md`
(architecture) first; this file covers the rules and traps that aren't obvious
from the code.

**This repository is PUBLIC.** Treat every commit, test, PR title/body and
comment as published.

## Hard rules

- **No real data in git, ever:** no names, card/account numbers, phone
  numbers, addresses, merchants tied to the owner, payees, real amounts,
  balances, property names or statement dates. Tests use synthetic fixtures
  (see `tests/conftest.py` and the `tests/test_*_cc.py` files). Re-read your
  diff for this before every commit.
- Real data lives only under `data/` and is git-ignored: `data/finance.db`,
  `data/inbox/`, `data/archive/`, `data/scrubbed/`, `data/finance.backup-*.db`.
  Don't publish it anywhere (no artifacts, gists, pastes or issue text).
- Only `snapshots` (aggregates) ever leave the machine, and only through
  `export_analysis.py` when the user asks. `ingest_pdf.py --ai` is the one
  opt-in exception (it sends extracted, PII-redacted text) and it's off by default.
- **Ask the user before:** writing to the DB beyond the import you were asked
  to do (starting balances, debts, deleting rows), committing, pushing,
  opening or merging a PR, or deleting files.
- **Never type a password.** Statement PDFs are often encrypted. Use
  `PFA_PDF_PASSWORD` from `.env`, or start the command in a terminal tab where
  the user types the password at the hidden prompt. Some banks use a different
  password per product, so the `.env` one may not open every file.
- Back up before a bulk DB write:
  `cp data/finance.db data/finance.backup-$(date +%F)-pre-<what>.db`.

## Environment

- Use the venv: `.venv/bin/python` (there is no bare `python` on this machine).
- Tests: `.venv/bin/python -m pytest -q` (CI runs Python 3.12 and 3.14).
- Agents often run in git worktrees under `.claude/worktrees/`, while
  the main checkout sits on `main`. The DB is shared: every worktree's scripts
  write to the same `data/finance.db` in the main checkout.

## The worktree/snapshot trap

`generate_snapshot.py --all` rewrites every stored snapshot with **whatever
code it is run from**. A worktree whose branch is behind `main` will silently
overwrite correct snapshots with wrong ones (this has happened several times:
net worth jumped by tens of millions because the old code didn't know about
the rental account).

**Regenerate snapshots only from the main checkout, after updating it:**

```bash
cd <repo root>   # the main checkout, not a worktree
git pull --ff-only
.venv/bin/python scripts/generate_snapshot.py --all
```

Do this after any import, recategorization or merge that changes the numbers.
Restart the dashboard after a merge too: it imports the code once at startup.

## How the money is modelled (read before changing snapshot logic)

- **Transfers aren't income or spending.** `classify.py` marks own-account
  moves as `transfer`: card-bill payments (`is_card_payment`), e-wallet
  top-ups, own-name transfers and rental payouts (`is_rental_payout`).
- **Credit cards** are accounts with `type='credit'`. If a `debts` row has the
  **same name** as the card account, the card's ledger is excluded from
  account balances and the debts row represents it (the balance is updated by
  hand from the latest statement). A card-bill payment from the bank is then
  subtracted from the bank balance in `account_balances()`.
- **Card credits** (refunds, installment conversions) offset spending in the
  category of the purchase they reverse (`card_credit_categories`). Income on a
  liability account is never household income.
- **Income basis** per month: `actual` (income rows recorded), `baseline`
  (none recorded, so `family_profile.monthly_income_total` is used) or
  `baseline+rental` (only rental income recorded). Months before the bank data
  starts are baseline estimates; say so when you present them.
- **Rental (Travelio):** see the `rental.py` docstring. Owner statements post
  income/expense to the operator account, and the bank payout is a transfer
  from it. `months_with_data()` ignores months with only rental rows, so old
  owner statements don't create snapshots.
- **Net worth** = account balances + latest investment valuations + asset
  values − debt balances. Assets with value 0 make it look much worse than it is.

## Importing statements

1. The user drops files into `data/inbox/<source>/` (`bca`, `bca-cc`,
   `mandiri-cc`, `jenius-cc`, `gopay`, `permata`, `seabank`, `travelio`). GoPay: `--account GoPay --type ewallet`.
   Permata: `--account "Permata ME Saver" --type bank` (only that section of the PDF is
   read; the mortgage instalment and money paid in are transfers, the loan is a `debts` row).
   SeaBank: `--type bank` into a `bank` account whose starting balance is the first
   statement's opening balance. 'ShopeePay' money in (a virtual-account top-up) and
   transfers to or from an `owner_names` name are transfers; everything else out is spending.
2. Dry run first; check that each statement reconciles with its printed totals:
   `.venv/bin/python scripts/ingest_pdf.py data/inbox/bca-cc --account "BCA Credit Card" --type cc --dry-run`
   (CSV/XLSX go through `ingest.py`; Travelio through `ingest_travelio.py`).
3. Import without `--dry-run`. Files already imported are skipped by
   **file hash** (`statements.file_hash`). A re-downloaded copy of the same
   statement can have a different hash, so compare the extracted text or the
   period before importing a suspicious "new" file.
4. `categorize.py apply`, then list uncategorized rows for the user. Save the
   user's answers with `categorize.py set "<merchant>" "<category>"` so future
   imports match.
5. Regenerate snapshots from the main checkout (above).
6. Archive the originals: move them to `data/archive/<source>/YYYY-MM.pdf`
   (cards: month the statement closed; bank/Travelio: month covered; Travelio
   adds `_statement_unitN`, `_booking_N` or `_bill`). Byte-identical duplicates
   go to the macOS Trash, not `rm`. `data/archive/README.txt` describes the scheme.

### Adding a bank parser

Add `scripts/parsers/<bank>_<product>.py` exposing `NAME`, `detect(text)`,
`parse(text, source_type, ctx)` and `reconcile(text, rows)`, then register it
in `scripts/parsers/__init__.py` (`PARSERS`). Follow `bca_cc.py` /
`mandiri_cc.py` / `jenius_cc.py`. `reconcile` must compare the parsed rows with
the statement's own totals and report `ok`. Tests go in
`tests/test_<bank>_<product>.py` with synthetic statement text only.

## Checking what's in the DB

Coverage changes with every import, so query it instead of trusting notes:

```bash
sqlite3 data/finance.db "SELECT a.name, MIN(substr(t.date,1,7)), MAX(substr(t.date,1,7)), COUNT(DISTINCT substr(t.date,1,7)) FROM transactions t JOIN accounts a ON a.id=t.account_id GROUP BY a.name"
sqlite3 data/finance.db "SELECT a.name, group_concat(substr(period_end,1,7),' ') FROM (SELECT * FROM statements ORDER BY period_end) s JOIN accounts a ON a.id=s.account_id GROUP BY a.name"
.venv/bin/python scripts/categorize.py stats
.venv/bin/python scripts/statement_coverage.py   # missing / not-yet-uploaded statements
.venv/bin/python scripts/setup.py debt list    # also: account/asset/goal/budget list
```

Gaps in the statement months, uncategorized rows, assets valued at 0 and
empty goals/budgets are the usual "what's missing" answer.

## Tools

- `scripts/dashboard.py`: local read-only web UI on 127.0.0.1:8765 (DB opened
  `mode=ro`, Host-header check, no external requests). Don't publish it.
- `scripts/statement_coverage.py`: per account, months with no statement between
  uploads and whether the next one should be out by now. Read-only; the
  dashboard shows it on Accounts (and a header badge).
- `scripts/scrub.py`: redacts personal data from PDF/XLSX/CSV/DOCX/TXT into
  `data/scrubbed/` before anything is shared. `--check` verifies the output.
- `scripts/setup.py`: accounts, debts, assets, goals, budgets, profile (no raw SQL).
- `scripts/rental.py`: per-apartment reports, cost tagging and rules.
- `scripts/recurring.py`: recurring payments/income (`recurring_items`). `detect`
  only reads; `add` is a DB write, so confirm the items with the user first. A
  charge billed to a card names the card as its account (it is paid through the
  card bill). Needs `migrate.py` on an existing DB. Card bills take their due
  date and minimum from the card's latest statement (`statements.due_date`,
  `balance_due`, `minimum_payment`, filled at import). For statements imported
  before that: `ingest_pdf.py data/archive/<card> --backfill` (dry run first).
  When something ends or pauses, use `stop`/`resume`/`skip` (DB writes) rather than
  `remove`, `--inactive` or editing the end date: the history and the plan's own
  end date stay. The dashboard's Upcoming tab is the plain list (`payment_list`);
  balances and history are CLI only.
  `check` (paid/late/missed) and `upcoming` (forecast) only read. `upcoming`
  counts scheduled items only, so an account funded by an unscheduled transfer
  shows as short: schedule it with `--kind transfer --to ACCOUNT`.

## GitHub workflow

- Branch from `origin/main`, one PR per change, merge commits (`gh pr merge N --merge`).
- Auto-merge is disabled on the repo: wait for CI (pytest 3.12 + 3.14), then merge.
- `--delete-branch` fails when `main` is checked out in another worktree, so
  delete the branch with `git push origin --delete <branch>`.
- After merging, fast-forward the main checkout and regenerate snapshots.
