# Personal Finance Advisor

A privacy-first, Indonesia-localized personal finance tracker and AI-assisted advisor.

- Raw financial data stays local (SQLite)
- Only aggregated monthly snapshots are shared with Claude for analysis
- Ingests expense sheets, receipt photos, and PDF statements (credit card,
  e-wallet, bank) — no direct bank account linking
- Duplicate statements/rows are detected and skipped automatically

See `docs/PLANNING.md` for architecture and `docs/finance_db_schema.md` for the full schema with sample data.

## Status
Core pipeline complete. Ingestion (sheets, receipts, PDF statements),
deduplication, categorization, snapshots, reconciliation, Dropbox sync, and
Claude export are all in `scripts/`.

## Setup
```bash
pip install -r requirements.txt             # pandas/openpyxl/pillow/pytesseract/pdfplumber/...
python scripts/init_db.py --reset --seed    # fresh DB (data/finance.db) with sample data
# upgrading an existing DB (safe to re-run after every pull):
python scripts/migrate.py
# mark credit cards / paylater as liability accounts (refunds aren't income):
python scripts/migrate.py --credit "BCA Card"
```
### Tests
```bash
pip install -r requirements-dev.txt
pytest
```
Every test uses a throwaway SQLite DB in a temp dir — nothing touches
`data/finance.db`, your `.env`, the network, or Tesseract (OCR and PDF text
extraction are stubbed). Known bugs are pinned as `xfail(strict=True)` tests,
so fixing one makes the suite tell you to drop the marker.

Receipt/scanned-PDF OCR also needs the Tesseract binary
(`brew install tesseract tesseract-lang` on macOS). The `--ai` PDF parser and
`export_analysis.py` are the only features that can talk to the network, and
only when you explicitly invoke them.

## Workflow
```bash
# 1. Create / reset the local DB (source of truth, git-ignored)
python scripts/init_db.py --reset --seed

# 1b. Set up your real accounts, debts, goals, budgets (no SQL needed).
#     Amounts take 15000000, 'Rp 15.000.000', 15jt, 1,5jt or 750rb.
#     A starting balance is the balance the day before your first import.
python scripts/setup.py account add "BCA Checking" --type bank --balance 12,5jt
python scripts/setup.py account add "BCA Credit Card" --type credit
python scripts/setup.py debt add "BCA Credit Card" --balance 9687566 --payment 1134889
python scripts/setup.py goal add "Emergency Fund" --target 75jt --date 2027-06-01 --priority High
python scripts/setup.py goal contribute "Emergency Fund" 2jt --date 2026-11-01
python scripts/setup.py budget set Groceries 3,5jt --month 2026-11 --through 2027-03
python scripts/setup.py profile set monthly_income_total 25jt
python scripts/setup.py account list          # also: debt/goal/budget/category list, profile show

# 2. Ingest expense data — one command auto-routes by file type
python scripts/ingest.py data/inbox/ --account "BCA Checking" --dry-run  # preview
python scripts/ingest.py data/inbox/ --account "BCA Checking"
#   CSV/XLSX -> sheet parser | images -> receipt OCR | PDF -> statement parser
# PDF statements (local parser is default; --ai sends extracted TEXT to Claude):
python scripts/ingest.py data/statements/ --type cc --account "BCA Card"
python scripts/ingest.py data/statements/hard.pdf --type ewallet --ai
# Password-protected statements: you'll be prompted securely, or:
python scripts/ingest.py data/statements/bca.pdf --type cc --password '...'  # or PFA_PDF_PASSWORD in .env

# 2b. Reconcile fuzzy cross-source duplicates (e.g. receipt + card statement)
python scripts/reconcile.py --cross-only
python scripts/reconcile.py --drop 42        # remove one reviewed row by id
python scripts/reconcile.py --mark-transfer 42 57   # re-type own-account moves

# 2c. Rental apartments managed by Travelio (see "Rental property" below)
python scripts/ingest_travelio.py data/inbox/travelio/            # dry run: parse + check totals
python scripts/ingest_travelio.py data/inbox/travelio/ --commit
python scripts/setup.py asset set "Apartment A" --value 650jt --acquired 500jt   # for yield
python scripts/rental.py rule add "IPL APARTEMEN A" --property "Apartment A" --kind ipl
python scripts/rental.py report

# 3. Categorize unknown merchants (learning loop feeds future ingests)
python scripts/categorize.py list
python scripts/categorize.py set "Warung Tegal" "Household"
python scripts/categorize.py review          # interactive
python scripts/categorize.py stats

# 3b. Recurring payments and income (the schedule behind the Upcoming list)
python scripts/recurring.py detect           # suggests items + prints an 'add' command for each
python scripts/recurring.py add "Phone" --kind bill --account "Card A" --day 15 --amount 250rb --mode average --pattern "mobile co"
python scripts/recurring.py add "Car loan" --kind loan --account "BCA Checking" --day 25 --amount 3jt --remaining 8
python scripts/recurring.py stop "Salary"     # it ended: no more payments (--from DATE); 'resume' brings it back
python scripts/recurring.py skip "Phone"      # leave out the next one only (--on DATE, --undo)
python scripts/recurring.py set "Phone" --amount 275rb   # new amount or --day
python scripts/recurring.py check            # paid / late / missed, last 4 months
python scripts/recurring.py upcoming         # next 45 days with running balance per account
python scripts/recurring.py list             # next due date + monthly totals; card bills
                                             # follow the latest statement's due date
python scripts/ingest_pdf.py data/archive/bca-cc --backfill --dry-run   # due dates of older statements

# 4. Roll up into monthly snapshots (the only data shared externally)
python scripts/generate_snapshot.py --all
python scripts/generate_snapshot.py 2026-08 --show   # inspect before sharing

# 5. Export a paste-ready Claude analysis prompt (aggregates only)
python scripts/export_analysis.py            # -> data/analysis_prompt.md
```

### View your data (local dashboard)
```bash
python scripts/dashboard.py          # opens http://127.0.0.1:8765 ; Ctrl+C to stop
```
- **Overview:** income, spending, savings rate and net worth for a month;
  income vs spending and net worth over time; spending by category (click one
  to see its transactions); budgets.
- **Transactions:** filter by month, account, type and category (including
  uncategorized), search descriptions, with totals.
- **Upcoming:** a plain list of scheduled payments and income for the next
  30–90 days (from `recurring.py`), with what was stopped or skipped. Change it
  with `recurring.py stop` / `resume` / `skip` / `set`. Balances after each
  payment and the paid/late history: `recurring.py upcoming` and `check`.
- **Accounts & goals:** balances per account, debts, goals.
- **Property:** per rental apartment: rent, Travelio fee, deductions,
  reimbursements, payout, your own costs, net income, nights and occupancy per
  month; 12-month net income and net yield on the asset's value.

It stays on this machine: the server listens on `127.0.0.1` only, opens the
database read-only, rejects requests that don't come from a local address,
and the page loads nothing from the internet. Numbers are computed live with
the same code as `generate_snapshot.py`, so they always match the snapshots.

### Optional: pull from Dropbox
Instead of local files, ingest straight from a Dropbox folder. Files are
downloaded to a temp dir, ingested, then deleted — receipt images are never
retained locally. Copy `.env.example` to `.env` and add your Dropbox app
credentials first.
```bash
python scripts/dropbox_sync.py list --folder /Finance/Inbox
python scripts/dropbox_sync.py pull --folder /Finance/Inbox --dry-run
python scripts/dropbox_sync.py pull --folder /Finance/Inbox --account "BCA Checking" \
    --type cc --archive /Finance/Done        # sheets + images + PDFs, then archive
# granular commands (pull-receipts / pull-sheets) still exist if you want them.
```

## Scripts
| Script | Purpose |
|--------|---------|
| `init_db.py` | Create the SQLite schema; `--seed` loads sample data |
| `migrate.py` | Upgrade an existing DB to the current schema; `--credit NAME` marks a card account |
| `setup.py` | Add/change/list accounts, debts, assets, goals + contributions, budgets, categories, profile |
| `ingest.py` | **Unified entry point** — auto-routes any file/folder by type |
| `ingest_core.py` | Shared dedup + insert (one place all ingesters write through) |
| `ingest_sheet.py` | CSV/XLSX → `transactions` (pandas, IDR/date parsing) |
| `ingest_receipt.py` | Receipt photos → `transactions` via pluggable OCR (`ocr_engines.py`) |
| `ingest_pdf.py` | PDF statements → `transactions` (text/OCR, local parser + opt-in `--ai`) |
| `parsers/` | Bank-specific statement layouts tried before the generic parser (credit cards: BCA, Mandiri, Jenius; accounts: BCA Tahapan, GoPay, Permata, SeaBank), with a totals check against the statement |
| `pii.py` | Redact card/account/NPWP/phone/email/address from statement text |
| `scrub.py` | Scrubbed **copies** of PDF/XLSX/CSV/DOCX/TXT for sharing (names, IDs, phones, cards, accounts, addresses) |
| `categorize.py` | Merchant→category learning loop + backfill |
| `reconcile.py` | Report/remove fuzzy cross-source duplicate transactions |
| `ingest_travelio.py` | Travelio owner statements + booking reports (PDF) → per-apartment tables and the `Travelio` ledger account |
| `rental.py` | Rental properties: own-cost tags/rules, payout reconciliation, per-property monthly report |
| `dashboard.py` | Local read-only web dashboard: overview charts, filterable transactions, upcoming payments, accounts, debts, goals, rental property |
| `generate_snapshot.py` | Monthly rollup → `snapshots` (income/expense/net worth/goals) |
| `export_analysis.py` | Snapshots → paste-ready, Indonesia-localized Claude prompt |
| `dropbox_sync.py` | Pull sheets/receipts/PDFs from a Dropbox folder into the pipeline |
| `dropbox_auth.py` | One-time helper to obtain a long-lived Dropbox refresh token |

## Income and transfers
A snapshot's income is the **income actually recorded that month** (salary
rows, freelance payments, etc.). If none was recorded — say you've only
imported card statements so far — it falls back to `monthly_income_total` from
`family_profile`. Each snapshot says which via `income_basis`
(`actual` / `baseline`), and the export tells Claude to treat baseline months
as estimates. Refunds and cashback on `credit` accounts are not income.

Moving money between your own accounts is a **transfer**: it counts as neither
income nor spending. The PDF parser marks these automatically:
- credit-card bill payments, on the bank statement (`PEMBAYARAN KARTU KREDIT`,
  `BAYAR KK`) and on the card statement (`PEMBAYARAN - TERIMA KASIH`, or any
  payment line with `--type cc`)
- e-wallet top-ups (`TOP UP GOPAY`, or any top-up with `--type ewallet`).
  Phone-credit top-ups (`TOP UP PULSA`) stay spending.
- transfers to or from your own name (or a household member's), once the names
  are in the profile: `setup.py profile set owner_names "Name One, Name Two"`.
  On BCA lines the name must be the recipient (the last ` / ` part): a payment
  to someone else whose note mentions you stays spending.
- transfers whose line never names you, such as a payment into another bank's
  top-up virtual account (`.../FTFVA/... 12345/SOMEBANK / ...`): list a
  fragment that identifies them with
  `setup.py profile set own_account_refs "12345/SOMEBANK"` (comma-separated).
  Only lines that are already bank transfers match, and the money still
  leaves the bank balance.
- not top-ups to someone else's wallet: a GoPay top-up to a family member's
  phone number names GoPay but isn't your tracked GoPay account. List those
  numbers with `setup.py profile set untracked_wallet_refs "0812..."` and the
  top-up stays spending.

Without this, importing both a bank and a card statement counted the card bill
as spending on top of the card charges it pays for. Rows imported before this
change can be fixed with `reconcile.py --mark-transfer ID ...` (the plain
`reconcile.py` listing shows the bank/card payment pair: same amount, close
dates). Then re-run `generate_snapshot.py --all`.

## Rental property (Travelio)
`ingest_travelio.py` reads the PDFs from the Travelio partner portal:
- **monthly statement** (AP Detail): rent per booking, Travelio's commission
  (*Komisi / Biaya Jasa*) and the VAT on it, reimbursements (IPL/SF, water and
  electricity, internet that Travelio passes back), deductions (*Hutang*:
  insurance, work orders), *Jumlah Transfer* and the *Paid* date. Each file is
  checked against its own printed totals before anything is stored.
- **monthly booking report:** check-in/out per booking → nights and occupancy
  (only for months a booking report covers).
- **bill statement** (utility meter readings): skipped. It names the guest, and
  its amounts already show up on the statement as reimbursement lines.

Each apartment becomes an **asset** (named after the listing; rename it with
`setup.py asset set NAME --rename ...`) plus a row in `properties`. Unit
numbers, bank details, guest names and free-text descriptions are not stored.
A re-downloaded month replaces the earlier copy, but a paid copy is never
replaced by an unpaid one.

**Counted once:** each statement is posted to a `Travelio` account as rent
(before commission) and reimbursements (income, category *Rental Income*) and
commission + VAT, insurance, maintenance (expenses), so the month nets to
the transfer amount. The payout that later arrives in your bank (`BI-FAST CR
... HORIZON INTERNUSA`, Travelio's company) is then a **transfer** from
`Travelio` to the bank, never income again. Bank imports do this
automatically once a property exists, and `ingest_travelio.py` re-types
payouts already imported (`rental.py reconcile` does the same on demand, and
reports any payout with no matching statement). Account balances follow the
money: `Travelio` keeps only payouts not yet paid.

The `25jt` profile baseline is salary only: a month with no salary rows but a
rental statement is `baseline+rental`. Months that only have Travelio rows
(statements go back years before your bank data) get no snapshot.

**Your own costs** (IPL, PBB, utilities, repairs) stay ordinary bank or card
expenses. Link them to an apartment with `rental.py tag ID --property NAME
--kind ipl|pbb|utilities|maintenance|insurance|other`, or save a rule
(`rental.py rule add TEXT ...`) that runs after each Travelio import. A mortgage
is a debt linked to the asset (`setup.py debt set "KPA ..." --asset NAME`); its
monthly payment shows as cash flow after debt service. Net yield = last 12
months' net income (payout − own costs) / the asset's current value.

Snapshots stay aggregate: rental income is part of total income, and the
Travelio fee/insurance/maintenance appear as category totals. No apartment
names, units or bookings leave the machine.

## Deduplication
Every ingested row gets a content hash (`dedup_hash`), so re-importing a sheet
or an overlapping statement skips rows already present. PDF statements are also
hashed as whole files, so re-processing the same file is a no-op. `reconcile.py`
catches fuzzy near-duplicates (same amount, close dates, different source) that
an exact hash can't — e.g. a snapped receipt that also lands on a card statement.

## Privacy
Raw `transactions`, `family_profile`, `investments`, `assets`, and `debts` never
leave the machine. Two features can reach the network, both explicit and opt-in:
`export_analysis.py` (you paste the aggregate snapshot yourself) and
`ingest_pdf.py --ai` (sends only the **extracted statement text**, never the PDF,
to Claude to structure hard layouts). The default PDF parser is fully local. The
DB and all `data/` outputs are git-ignored.

### PII redaction (`pii.py`)
Before any `--ai` send, statement text is **redacted** — card numbers (incl.
Luhn-checked and 4-4-4-4 groups), bank account numbers, NPWP, phone, and email
are masked to `[CARD]`/`[ACCT]`/`[NPWP]`/`[PHONE]`/`[EMAIL]`; IDR amounts are
preserved. Card/account numbers are also stripped from transaction descriptions
before they're stored locally. Preview what would be removed:
```bash
python scripts/pii.py data/statements/bca.pdf --addresses
python scripts/ingest_pdf.py data/x.pdf --ai          # redaction on by default
python scripts/ingest_pdf.py data/x.pdf --ai --no-redact   # opt out (not advised)
```
Note: structured identifiers are removed deterministically; **cardholder names
and free-form addresses are only best-effort** (names need NER) — review the
`pii.py` preview if a statement puts a name in an unusual place.

### Scrubbing documents before you share them (`scrub.py`)
To show a statement, spreadsheet or letter to an advisor (or to Claude), make a
scrubbed **copy** first. It runs fully offline: [Microsoft Presidio](https://github.com/microsoft/presidio)
finds the data (with Indonesian rules for BCA-style lines, NIK, NPWP, +62
phones, labels like `Nama:` / `Kepada Yth.`), and [PyMuPDF](https://pymupdf.readthedocs.io)
does real PDF redaction: the text under each box is deleted, not covered.
Originals are never changed. Output goes to `data/scrubbed/` (git-ignored).
```bash
python scripts/scrub.py data/inbox/bca                 # whole folder
python scripts/scrub.py statement.pdf --out ~/Desktop/share
python scripts/scrub.py file.xlsx --check              # counts only, writes nothing
python scripts/scrub.py file.pdf --show                # list each value found (your terminal only)
python scripts/scrub.py letter.docx --ner              # + name model for free text
python scripts/scrub.py file.pdf --term "Endah" --allow "BCA"
```
- **Replaced:** names (`[NAME_1]`), phone, email, NIK, NPWP, card, account,
  IBAN, address, date of birth. **Kept:** amounts, dates, merchants. The same
  value always gets the same tag in a file, so you can still see that
  `[NAME_3]` received five transfers.
- **Your own names:** `owner_names` in the profile plus one name per line in
  `data/pii_terms.txt` (git-ignored) are always removed. Words to never remove
  go in `data/pii_allow.txt`.
- **Spreadsheets:** a header or label cell such as `Nama`, `No Rekening`,
  `Alamat`, `NIK` or `Telp` marks the cell to its right and the column below
  it. Formulas are left alone. Pictures and pivot tables are removed.
- **PDFs:** metadata, links, attachments, form values and hidden text are
  stripped. Scanned pages are OCR'd with Tesseract (`ind+eng`). A page that
  can't be read stops that file from being written. Each output is re-read to
  check nothing detectable is left. Encrypted PDFs use `PFA_PDF_PASSWORD` or
  prompt you.
- **Word:** body, tables, headers, footers, footnotes, comments, tracked
  deletions, field codes and author fields.
- **`--ner`** adds spaCy's multilingual model (`xx_ent_wiki_sm`) for names in
  free text (letters, notes). It is off by default because it also flags
  merchants. Install it once with `python -m spacy download xx_ent_wiki_sm`.
- **Review the copy before sharing.** No tool catches everything. Pictures
  inside Word files are not read.
