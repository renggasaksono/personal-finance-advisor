#!/usr/bin/env python3
"""Scrub personal data from documents before they leave this machine.

Writes a redacted COPY of PDFs, Excel workbooks, CSVs, Word documents and
text files. Originals are never modified. Everything runs offline:

  - Microsoft Presidio (analyzer) finds the personal data, using the
    Indonesian rules below plus its own email / card (Luhn) / IBAN / phone
    recognizers. No model is downloaded at runtime.
  - PyMuPDF does true PDF redaction: the text under each box is removed from
    the file, not just covered. Metadata, links, attachments, form values
    and hidden text layers are stripped too.
  - openpyxl and python-docx rewrite Excel and Word files in place of the copy.

What is replaced, and the tag it becomes:
  NAME     payees/payers on bank lines ('TRANSFER KE 008 <name>', FTSCY notes,
           'BCA CARD <card> <name>', '@ @<payer>'), values after labels such
           as 'Nama:' / 'Kepada Yth.', columns headed Nama / Penerima / ...,
           your own names (owner_names in the profile, data/pii_terms.txt,
           --term), and with --ner any person name the multilingual model finds
  PHONE  EMAIL  NIK  NPWP  CARD  ACCT  IBAN  ADDRESS  DOB
Kept: amounts, dates, merchants, categories. That is what an advisor needs.

Each distinct value gets the same numbered tag everywhere in one file
([NAME_1] is one person throughout), so patterns such as recurring transfers
to the same person stay visible without the identity.

Usage:
  python scripts/scrub.py data/inbox/bca              # -> data/scrubbed/bca/...
  python scripts/scrub.py statement.pdf --out ~/Desktop/share
  python scripts/scrub.py file.xlsx --check           # counts only, writes nothing
  python scripts/scrub.py file.pdf --show             # list what was found (local only)
  python scripts/scrub.py file.docx --ner             # + name model (xx_ent_wiki_sm)
  python scripts/scrub.py file.pdf --term "Endah" --allow "BCA"
Encrypted PDFs: password from PFA_PDF_PASSWORD (.env), else prompted.

Limits: pictures (logos, photos of a KTP pasted into a file) are not read,
except scanned PDF pages, which are OCR'd with Tesseract. A PDF page that
cannot be read is never written out half-scrubbed: the file is skipped.
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pii  # noqa: E402
from init_db import DEFAULT_DB  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "data" / "scrubbed"
TERMS_FILE = ROOT / "data" / "pii_terms.txt"     # gitignored (data/*.txt)
ALLOW_FILE = ROOT / "data" / "pii_allow.txt"
SUPPORTED = {".pdf", ".xlsx", ".xlsm", ".csv", ".docx", ".txt", ".md"}
NER_MODEL = "xx_ent_wiki_sm"
LANG = "en"            # Presidio's language slot; the rules below are language-neutral

# Presidio entity -> tag written into the document.
LABELS = {"PERSON": "NAME", "EMAIL_ADDRESS": "EMAIL", "CREDIT_CARD": "CARD",
          "IBAN_CODE": "IBAN", "PHONE_NUMBER": "PHONE"}
_NUMERIC = {"PHONE", "CARD", "ACCT", "NIK", "NPWP", "IBAN"}


# ---- rules ------------------------------------------------------------------

_SEP = r"(?:[ \t]*/[ \t]*|[ \t]*\n[ \t]*)"       # BCA: multi-line cell, or ' / '-joined
_WORD = r"[A-Za-z][A-Za-z.,'`-]*"
_NAME = rf"{_WORD}(?:[ \t]+{_WORD}){{0,5}}"
# Noise BCA prints after a payee's name.
_NAME_TAIL = re.compile(r"(?:[ \t]+(?:M-BCA|MBKBKE\b.*|Kota\b.*))+$", re.I)
_HONORIFIC = r"(?:(?:Bpk|Bapak|Ibu|Sdr|Sdri|Tn|Ny|Nn|Mr|Mrs|Ms)\.?[ \t]+)?"
# A capitalised name of up to five words; case-sensitive even inside re.I rules.
_CAP_NAME = r"(?-i:[A-Z][A-Za-z.'`-]*(?:[ \t]+[A-Z][A-Za-z.'`-]*){0,4})"
# Capitalised words on statements that are not people.
_PRODUCT_WORDS = {"jenius", "bank", "kartu", "kredit", "utama", "tambahan", "smbc", "bca",
                  "primary", "supplementary", "nomor", "total", "tagihan", "indonesia",
                  "visa", "mastercard", "debit", "card", "credit"}


def _not_product_word(m: re.Match) -> bool:
    first = m.group("v").split()[0].lower().strip(".,")
    return first not in _PRODUCT_WORDS

# (entity, pattern, score, group, validate)
def _nik_ok(m: re.Match) -> bool:
    d = m.group(0)
    day = int(d[6:8])
    day = day - 40 if day > 40 else day          # women: day + 40
    return 11 <= int(d[:2]) <= 94 and 1 <= day <= 31 and 1 <= int(d[8:10]) <= 12


def _card_digits_ok(m: re.Match) -> bool:
    return 13 <= len(re.sub(r"\D", "", m.group(0))) <= 19


def _not_rupiah(m: re.Match) -> bool:
    return "rp" not in m.string[max(0, m.start() - 4):m.start()].lower()


RULES = [
    # Payee / payer on bank lines.
    ("PERSON", re.compile(
        rf"\b(?:TRANSFER|TRF(?:[ \t]+QR)?|BIAYA[ \t]+TXN|FEE[ \t]+TRF(?:[ \t]+QR)?)"
        rf"[ \t]+(?:KE|DR|DARI)[ \t]+\d{{3}}[ \t]+(?P<v>{_NAME})", re.I), 0.75, "v", None),
    # BCA e-banking transfer: everything after the amount is notes + name
    # (notes can start with a digit: '1X2').
    ("PERSON", re.compile(
        rf"/FTSCY/\S+{_SEP}[\d.,]+(?P<v>(?:{_SEP}[^/\n\[][^/\n]*){{1,3}})", re.I),
        0.75, "v", lambda m: re.search(r"[A-Za-z]", m.group("v"))),
    # Card bill payment names the card holder after the card number.
    ("PERSON", re.compile(
        rf"\bCARD[ \t]+(?:\d[\d X*-]{{11,22}}\d|\[CARD\])[ \t]+(?P<v>{_NAME})", re.I),
        0.75, "v", None),
    # Salary / auto-credit payer: 'NTRF@... @BCA... @ @PT MAJU JAYA'.
    ("PERSON", re.compile(r"@[ \t]*@[ \t]*(?P<v>[A-Za-z][^@\n/]*)"), 0.7, "v", None),
    # Labelled names: 'Nama: Budi', 'Kepada Yth. Ibu Dewi Lestari', and card
    # statements that print the label on one line and the holder on the next
    # ('Pemilik Kartu Utama\nBUDI SANTOSO', 'Pemegang Kartu\nBUDI SANTOSO').
    ("PERSON", re.compile(
        r"\b(?:Nama(?:[ \t]+(?:Nasabah|Pemilik|Lengkap|Pemegang[ \t]+Kartu))?|Name|"
        r"Customer[ \t]+Name|Atas[ \t]+Nama|a\.n\.|Kepada[ \t]+Yth\.?|Yth\.|"
        r"(?:Pemilik|Pemegang)[ \t]+Kartu(?:[ \t]+(?:Utama|Tambahan))?|"
        r"(?:Primary[ \t]+|Supplementary[ \t]+)?Card[ \t]*holder(?:[ \t]+Name)?)"
        # The next line counts only if it is not another label ('No. Rekening: ...').
        r"[ \t]*[:.]?[ \t]*(?:\n[ \t]*(?!(?:No|Nomor)\b)(?![^\n]*:))?"
        # Names are capitalised (case-sensitive here), so running text after a
        # label ('Pemegang Kartu wajib membayar') is left alone.
        + _HONORIFIC + rf"(?P<v>{_CAP_NAME})", re.I),
        0.7, "v", _not_product_word),
    # Card statements head each card's transactions with the holder's name on
    # the line above the masked card number ('BUDI SANTOSO\n411111******1111').
    ("PERSON", re.compile(
        # A card-brand word may lead the line ('x-Card BUDI SANTOSO').
        rf"(?m)^[ \t]*(?:\S*(?i:card)\S*[ \t]+)?(?P<v>{_CAP_NAME})[ \t]*\n"
        rf"[ \t]*\d{{4,6}}[ \t-]?\d{{0,2}}[*xX•]{{2,}}"),
        0.7, "v", _not_product_word),
    ("PERSON", re.compile(
        r"\b(?:Bpk|Bapak|Ibu|Sdr|Sdri)\.?[ \t]+(?P<v>[A-Z][a-z]+(?:[ \t]+[A-Z][a-z]+){0,3})"),
        0.6, "v", None),
    ("ADDRESS", re.compile(rf"(?im)(?P<v>(?:{pii._ADDR_HINT.pattern}).*$)"), 0.6, "v", None),
    ("NIK", re.compile(r"(?<![\d.,])\d{16}(?![\d.,])"), 0.7, 0, _nik_ok),
    ("NPWP", pii._NPWP, 0.85, 0, None),
    ("NPWP", re.compile(r"\bNPWP[ \t]*[:.]?[ \t]*(?P<v>\d[\d.\- ]{13,20}\d)", re.I),
        0.85, "v", None),
    ("PHONE_NUMBER", pii._PHONE, 0.6, 0, None),
    ("CREDIT_CARD", re.compile(                   # masked: 4111 11XX XXXX 1111
        r"\b\d{4}[ -]?\d{2}[X*x•]{2}[ -]?[X*x•]{4}[ -]?\d{4}\b|\b\d{6}[X*x•]{6}\d{4}\b"),
        0.75, 0, None),
    ("CREDIT_CARD", pii._CARD_GROUPS, 0.6, 0, _card_digits_ok),
    ("ACCT", pii._LONG_DIGITS, 0.5, 0, _not_rupiah),
    ("ACCT", re.compile(
        r"\b(?:no\.?[ \t]*rek(?:ening)?|nomor[ \t]+rekening|rekening|norek|"
        r"account[ \t]*(?:no\.?|number)|acc(?:t)?\.?[ \t]*no\.?|a/c)"
        r"[ \t]*[:.#]?[ \t]*(?P<v>\d[\d\- ]{4,20}\d)", re.I), 0.7, "v", None),
    ("EMAIL_ADDRESS", pii._EMAIL, 0.6, 0, None),
]

# Spreadsheet labels: a cell holding only one of these marks the cell to its
# right and the column below it as that kind of value.
_LABEL_WORDS = {
    "PERSON": ["nama", "nama nasabah", "nama lengkap", "nama pemilik", "name",
               "full name", "customer name", "account name", "atas nama", "a.n",
               "pemilik rekening", "penerima", "pengirim", "beneficiary",
               "recipient", "sender", "payee", "nama penerima", "nama pengirim"],
    "ACCT": ["no rekening", "no. rekening", "nomor rekening", "rekening", "no rek",
             "no. rek", "norek", "account no", "account number", "acct no",
             "rekening tujuan"],
    "PHONE_NUMBER": ["telepon", "telp", "no telp", "no. telp", "no hp", "no. hp", "hp",
                     "handphone", "phone", "mobile", "whatsapp", "wa", "nomor hp"],
    "EMAIL_ADDRESS": ["email", "e-mail"],
    "ADDRESS": ["alamat", "address", "alamat rumah", "domisili"],
    "NIK": ["nik", "no ktp", "no. ktp", "ktp", "nomor ktp", "id number"],
    "NPWP": ["npwp", "no npwp"],
    "DOB": ["tanggal lahir", "tgl lahir", "tgl. lahir", "date of birth", "dob",
            "tempat/tanggal lahir", "tempat, tanggal lahir", "ttl"],
}
_LABELS = {w: ent for ent, words in _LABEL_WORDS.items() for w in words}

# Words the name model tags as people on statements but are not.
_NER_STOP = {"nama", "saldo", "kepada", "yth", "transfer", "kartu", "debit", "kredit",
             "tanggal", "keterangan", "mutasi", "rekening", "bank", "total"}

_BORING = re.compile(r"[\d\s.,:/()+\-]*")       # amounts, dates: nothing to find


def _label_of(value) -> str | None:
    if not isinstance(value, str):
        return None
    key = re.sub(r"\s+", " ", value.strip().lower()).rstrip(":*. ").strip()
    return _LABELS.get(key)


def _norm(label: str, value: str) -> str:
    if label in _NUMERIC:
        return re.sub(r"\D", "", value) or value.upper()
    return re.sub(r"\s+", " ", value).strip().upper()


# ---- engine -----------------------------------------------------------------

def _offline_tldextract() -> None:
    """Presidio's email check uses tldextract, which fetches the public-suffix
    list on first use. Point it at the copy bundled with the package."""
    import tldextract
    from tldextract import tldextract as _mod
    _mod.TLD_EXTRACTOR = tldextract.TLDExtract(suffix_list_urls=())


def _make_rule_recognizer(entity, pattern, score, group, validate):
    from presidio_analyzer import LocalRecognizer, RecognizerResult

    class RuleRecognizer(LocalRecognizer):
        def load(self):
            pass

        def analyze(self, text, entities, nlp_artifacts=None):
            out = []
            for m in pattern.finditer(text):
                if validate and not validate(m):
                    continue
                s, e = m.span(group)
                if s < 0:
                    continue
                value = text[s:e]
                if entity == "PERSON":
                    value = _NAME_TAIL.sub("", value)
                stripped = value.strip(" \t\n/,.")
                if not stripped or not re.search(r"[A-Za-z0-9]", stripped):
                    continue
                s += value.index(stripped)
                out.append(RecognizerResult(entity, s, s + len(stripped), score))
            return out

    return RuleRecognizer(supported_entities=[entity], supported_language=LANG,
                          name=f"rule_{entity}_{abs(hash(pattern.pattern)) % 10**6}")


class Scrubber:
    def __init__(self, terms=(), allow=(), ner: bool = False, threshold: float = 0.4):
        logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)
        _offline_tldextract()
        import spacy
        from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
        from presidio_analyzer.nlp_engine import NerModelConfiguration, SpacyNlpEngine
        from presidio_analyzer.predefined_recognizers import (
            CreditCardRecognizer, EmailRecognizer, IbanRecognizer, PhoneRecognizer,
            SpacyRecognizer)

        if ner and not spacy.util.is_package(NER_MODEL):
            raise SystemExit(f"--ner needs the {NER_MODEL} model:\n"
                             f"  .venv/bin/python -m spacy download {NER_MODEL}")
        pipeline = spacy.load(NER_MODEL) if ner else spacy.blank("xx")

        class LocalEngine(SpacyNlpEngine):
            """Never downloads: uses the pipeline loaded above."""
            def load(self):
                self.nlp = {LANG: pipeline}

        engine = LocalEngine(
            models=[{"lang_code": LANG, "model_name": NER_MODEL}],
            ner_model_configuration=NerModelConfiguration(
                model_to_presidio_entity_mapping={"PER": "PERSON"},
                labels_to_ignore=["LOC", "ORG", "MISC"]))
        engine.load()

        registry = RecognizerRegistry(supported_languages=[LANG])
        for rec in (EmailRecognizer(), CreditCardRecognizer(), IbanRecognizer(),
                    PhoneRecognizer(supported_regions=("ID",))):
            registry.add_recognizer(rec)
        for rule in RULES:
            registry.add_recognizer(_make_rule_recognizer(*rule))
        terms = sorted({t.strip() for t in terms if len(t.strip()) >= 3}, key=len, reverse=True)
        if terms:
            alt = "|".join(r"\s+".join(map(re.escape, t.split())) for t in terms)
            registry.add_recognizer(_make_rule_recognizer(
                "PERSON", re.compile(rf"(?<![A-Za-z])(?:{alt})(?![A-Za-z])", re.I),
                0.95, 0, None))
        if ner:
            registry.add_recognizer(SpacyRecognizer(supported_entities=["PERSON"],
                                                    supported_language=LANG))
        self.ner = ner
        self.threshold = threshold
        self.allow = {_norm("X", a) for a in allow if a.strip()}
        self.analyzer = AnalyzerEngine(registry=registry, nlp_engine=engine,
                                       supported_languages=[LANG])
        self._cache: dict[str, list[tuple[int, int, str]]] = {}

    def find(self, text: str) -> list[tuple[int, int, str]]:
        """Non-overlapping (start, end, tag-label) spans, in order."""
        if not text or _BORING.fullmatch(text) and len(re.sub(r"\D", "", text)) < 8:
            return []
        if text in self._cache:
            return self._cache[text]
        results = self.analyzer.analyze(text=text, language=LANG,
                                        score_threshold=self.threshold)
        # Longest first: a whole payee name beats a known first name inside it.
        results.sort(key=lambda r: (-(r.end - r.start), -r.score, r.start))
        taken: list[tuple[int, int, str]] = []
        for r in results:
            value = text[r.start:r.end]
            if any(r.start < e and s < r.end for s, e, _ in taken):
                continue
            if _norm("X", value) in self.allow:
                continue
            # The phone library reads some amounts ('12345.67') as numbers:
            # a phone number has no decimal separators and starts with 0 / + / (.
            if r.entity_type == "PHONE_NUMBER" and (
                    re.search(r"[.,]", value) or not re.match(r"\s*[0+(]", value)):
                continue
            if (r.entity_type == "PERSON" and r.recognition_metadata
                    and "Spacy" in str(r.recognition_metadata.get("recognizer_name", ""))
                    and (value.lower().strip(" .") in _NER_STOP or len(value) < 3
                         or re.search(r"\d", value))):
                continue
            taken.append((r.start, r.end, LABELS.get(r.entity_type, r.entity_type)))
        taken.sort()
        self._cache[text] = taken
        return taken

    def scrub(self, text: str, tagger: "Tagger") -> str:
        spans = self.find(text)
        if not spans:
            return text
        out, pos = [], 0
        for s, e, label in spans:
            out.append(text[pos:s])
            out.append(tagger.tag(label, text[s:e]))
            pos = e
        out.append(text[pos:])
        return "".join(out)


@dataclass
class Tagger:
    """Same value -> same numbered tag within one file."""
    ids: dict = field(default_factory=dict)
    counts: Counter = field(default_factory=Counter)
    found: list = field(default_factory=list)

    def tag(self, label: str, value: str) -> str:
        label = LABELS.get(label, label)
        key = (label, _norm(label, value))
        if key not in self.ids:
            self.ids[key] = sum(1 for k in self.ids if k[0] == label) + 1
            self.found.append((f"{label}_{self.ids[key]}", value))
        self.counts[label] += 1
        return f"[{label}_{self.ids[key]}]"

    def distinct(self) -> Counter:
        return Counter(k[0] for k in self.ids)


@dataclass
class Result:
    src: Path
    dst: Path | None
    tagger: Tagger = field(default_factory=Tagger)
    warnings: list[str] = field(default_factory=list)
    written: bool = False
    failed: bool = False


# ---- spreadsheets (CSV, XLSX) -------------------------------------------------

def _forced_cells(grid: list[list]) -> dict[tuple[int, int], str]:
    """Cells whose label (left of it, or heading its column) says what it is."""
    forced: dict[tuple[int, int], str] = {}
    for r, row in enumerate(grid):
        for c, value in enumerate(row):
            ent = _label_of(value)
            if not ent:
                continue
            if c + 1 < len(row) and row[c + 1] not in (None, "") \
                    and not _label_of(row[c + 1]):
                forced[(r, c + 1)] = ent
            for r2 in range(r + 1, len(grid)):
                below = grid[r2][c] if c < len(grid[r2]) else None
                if below in (None, "") or _label_of(below):
                    break
                forced[(r2, c)] = ent
    return forced


def scrub_csv(src: Path, dst: Path | None, sc: Scrubber, res: Result) -> None:
    raw = src.read_bytes()
    try:
        text, enc = raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        text, enc = raw.decode("latin-1"), "latin-1"
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text, newline=""), dialect))
    forced = _forced_cells(rows)
    out = [[res.tagger.tag(forced[(r, c)], cell) if (r, c) in forced
            else sc.scrub(cell, res.tagger) for c, cell in enumerate(row)]
           for r, row in enumerate(rows)]
    if dst:
        with open(dst, "w", newline="", encoding=enc) as f:
            csv.writer(f, dialect).writerows(out)


def scrub_xlsx(src: Path, dst: Path | None, sc: Scrubber, res: Result) -> None:
    import openpyxl
    from openpyxl.comments import Comment

    wb = openpyxl.load_workbook(src, keep_vba=src.suffix.lower() == ".xlsm")
    formulas = images = pivots = 0
    for ws in wb.worksheets:
        cells = list(ws.iter_rows())
        grid = [[cell.value for cell in row] for row in cells]
        forced = _forced_cells(grid)
        for r, row in enumerate(cells):
            for c, cell in enumerate(row):
                v = cell.value
                if v is None:
                    continue
                if (r, c) in forced:
                    cell.value = res.tagger.tag(forced[(r, c)], str(v))
                elif cell.data_type == "f":
                    formulas += 1
                elif isinstance(v, str):
                    new = sc.scrub(v, res.tagger)
                    if new != v:
                        cell.value = new
                elif isinstance(v, int) and not isinstance(v, bool) and len(str(abs(v))) >= 12:
                    # Account / card / phone numbers typed in as numbers.
                    s = str(v)
                    new = sc.scrub(s, res.tagger)
                    if new != s:
                        cell.value = new
                if cell.comment:
                    cell.comment = Comment(sc.scrub(cell.comment.text, res.tagger), "")
        for hf in (ws.oddHeader, ws.oddFooter, ws.evenHeader, ws.evenFooter,
                   ws.firstHeader, ws.firstFooter):
            for part in (hf.left, hf.center, hf.right):
                if part.text:
                    part.text = sc.scrub(part.text, res.tagger)
        title = sc.scrub(ws.title, res.tagger)
        if title != ws.title:
            ws.title = re.sub(r"[\[\]\\/?*:]", "", title)[:31]   # chars Excel forbids
        images += len(ws._images)
        pivots += len(ws._pivots)
        ws._images = []           # pictures can't be checked: drop them
        ws._pivots = []           # pivot caches hold a full copy of the source data
    props = wb.properties
    props.creator = props.lastModifiedBy = None
    for attr in ("title", "subject", "description", "keywords", "category"):
        if getattr(props, attr):
            setattr(props, attr, sc.scrub(getattr(props, attr), res.tagger))
    if formulas:
        res.warnings.append(f"{formulas} formula cell(s) left as they are")
    if images:
        res.warnings.append(f"{images} picture(s) removed (not checked)")
    if pivots:
        res.warnings.append(f"{pivots} pivot table(s) removed (they cache raw data)")
    if dst:
        wb.save(dst)


# ---- Word (DOCX) --------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_DOCX_TEXT_PART = re.compile(
    r"^/word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments\w*)\.xml$")


def _scrub_paragraph(p, sc: Scrubber, tagger: Tagger) -> None:
    # Only this paragraph's own text (text boxes nest whole paragraphs).
    nodes = [t for t in p.iter(_W + "t")
             if next(t.iterancestors(_W + "p"), None) is p]
    texts = [n.text or "" for n in nodes]
    full = "".join(texts)
    spans = sc.find(full)
    if not spans:
        return
    starts = {s: tagger.tag(label, full[s:e]) for s, e, label in spans}
    hidden = [False] * len(full)
    for s, e, _ in spans:
        for k in range(s, e):
            hidden[k] = True
    pos = 0
    for node, text in zip(nodes, texts):
        parts = []
        for k in range(pos, pos + len(text)):
            if k in starts:
                parts.append(starts[k])
            if not hidden[k]:
                parts.append(full[k])
        node.text = "".join(parts)
        node.set(_XML_SPACE, "preserve")
        pos += len(text)


def _scrub_word_xml(root, sc: Scrubber, tagger: Tagger) -> None:
    for p in root.iter(_W + "p"):
        _scrub_paragraph(p, sc, tagger)
    # Tracked deletions and field codes (e.g. mailto: links) hold text too.
    for tag in ("delText", "instrText"):
        for node in root.iter(_W + tag):
            if node.text:
                node.text = sc.scrub(node.text, tagger)
    for node in root.iter(_W + "fldSimple"):
        instr = node.get(_W + "instr")
        if instr:
            node.set(_W + "instr", sc.scrub(instr, tagger))


def scrub_docx(src: Path, dst: Path | None, sc: Scrubber, res: Result) -> None:
    import docx
    from docx.opc.part import XmlPart
    from docx.oxml.parser import parse_xml
    from lxml import etree

    doc = docx.Document(str(src))
    images = 0
    for part in doc.part.package.iter_parts():
        name = str(part.partname)
        if name.startswith("/word/media/"):
            images += 1
        if _DOCX_TEXT_PART.match(name):
            if isinstance(part, XmlPart):
                _scrub_word_xml(part.element, sc, res.tagger)
            else:
                root = parse_xml(part.blob)
                _scrub_word_xml(root, sc, res.tagger)
                part._blob = etree.tostring(root, xml_declaration=True,
                                            encoding="UTF-8", standalone=True)
        elif name == "/docProps/app.xml":
            root = etree.fromstring(part.blob)
            for el in root:
                if etree.QName(el).localname in ("Company", "Manager"):
                    el.text = ""
            part._blob = etree.tostring(root, xml_declaration=True,
                                        encoding="UTF-8", standalone=True)
        for rel in list(getattr(part, "rels", {}).values()):
            if rel.is_external and sc.find(rel.target_ref.replace("mailto:", " ")):
                rel._target = "#"
    cp = doc.core_properties
    cp.author = cp.last_modified_by = ""
    for attr in ("title", "subject", "keywords", "comments", "category"):
        if getattr(cp, attr):
            setattr(cp, attr, sc.scrub(getattr(cp, attr), res.tagger))
    if images:
        res.warnings.append(f"{images} picture(s) kept but not checked")
    if dst:
        doc.save(str(dst))


# ---- PDF ------------------------------------------------------------------------

def _pdf_password() -> str | None:
    pw = os.environ.get("PFA_PDF_PASSWORD")
    if not pw:
        try:
            from dropbox_sync import load_env
            pw = (load_env() or {}).get("PFA_PDF_PASSWORD")
        except Exception:
            pw = None
    if not pw and sys.stdin.isatty():
        import getpass
        pw = getpass.getpass("PDF password: ")
    return pw


def _page_chars(page, textpage=None):
    """Page text plus, per character, its box and line number."""
    chars, boxes, lines = [], [], []
    line_no = 0
    d = page.get_text("rawdict", textpage=textpage)
    for block in d["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                for ch in span["chars"]:
                    chars.append(ch["c"])
                    boxes.append(ch["bbox"])
                    lines.append(line_no)
            chars.append("\n")
            boxes.append(None)
            lines.append(line_no)
            line_no += 1
    return "".join(chars), boxes, lines


def _redact_rects(s: int, e: int, boxes, lines):
    import pymupdf
    by_line: dict[int, list] = {}
    for k in range(s, e):
        if boxes[k] is not None:
            by_line.setdefault(lines[k], []).append(boxes[k])
    for bxs in by_line.values():
        x0 = min(b[0] for b in bxs); y0 = min(b[1] for b in bxs)
        x1 = max(b[2] for b in bxs); y1 = max(b[3] for b in bxs)
        h = y1 - y0
        # Inset a little so neighbouring characters (an amount right after a
        # card number) are not caught by the box edge.
        dx = min(0.4, (x1 - x0) * 0.02)
        yield pymupdf.Rect(x0 + dx, y0 + h * 0.2, x1 - dx, y1 - h * 0.2)


def scrub_pdf(src: Path, dst: Path | None, sc: Scrubber, res: Result) -> None:
    import pymupdf

    doc = pymupdf.open(src)
    if doc.needs_pass:
        pw = _pdf_password()
        if not pw or not doc.authenticate(pw):
            res.failed = True
            res.warnings.append("encrypted: set PFA_PDF_PASSWORD or run in a terminal")
            return
    unreadable, ocr_pages = [], 0
    for page in doc:
        tp = None
        text, boxes, lines = _page_chars(page)
        if not text.strip() and page.get_images():
            try:
                tp = page.get_textpage_ocr(language="ind+eng", dpi=300, full=True)
                text, boxes, lines = _page_chars(page, tp)
                ocr_pages += 1
            except Exception:
                unreadable.append(page.number + 1)
                continue
        for s, e, label in sc.find(text):
            tag = res.tagger.tag(label, text[s:e])
            for rect in _redact_rects(s, e, boxes, lines):
                page.add_redact_annot(rect, text=tag, fontsize=max(3, min(8, rect.height * 0.9)),
                                      fill=(0, 0, 0), text_color=(1, 1, 1), cross_out=False)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS)
    if unreadable:
        res.failed = True
        res.warnings.append(f"page(s) {unreadable} have no text and OCR failed "
                            "(install Tesseract): file NOT written")
        return
    if ocr_pages:
        res.warnings.append(f"{ocr_pages} scanned page(s) read by OCR: check the result")
    doc.scrub(redactions=False)       # metadata, links, attachments, hidden text, forms
    if not dst:
        return
    doc.save(dst, garbage=4, deflate=True, clean=True)
    # Verify: nothing detectable is left in the saved file's text layer.
    left = 0
    with pymupdf.open(dst) as out:
        for page in out:
            left += len(sc.find(page.get_text()))
    if left:
        res.warnings.append(f"verify: {left} item(s) still detectable in the output")


# ---- plain text ---------------------------------------------------------------

def scrub_txt(src: Path, dst: Path | None, sc: Scrubber, res: Result) -> None:
    text = src.read_text(encoding="utf-8", errors="replace")
    out = "\n".join(sc.scrub(line, res.tagger) for line in text.split("\n"))
    if dst:
        dst.write_text(out, encoding="utf-8")


HANDLERS = {".pdf": scrub_pdf, ".xlsx": scrub_xlsx, ".xlsm": scrub_xlsx,
            ".csv": scrub_csv, ".docx": scrub_docx, ".txt": scrub_txt, ".md": scrub_txt}


# ---- driver ---------------------------------------------------------------------

def load_terms(db: Path | None, extra=()) -> list[str]:
    """Your own names: profile owner_names, data/pii_terms.txt, --term."""
    terms = list(extra)
    if db and Path(db).exists():
        with sqlite3.connect(db) as conn:
            try:
                row = conn.execute(
                    "SELECT value FROM family_profile WHERE key='owner_names'").fetchone()
            except sqlite3.Error:
                row = None
        if row and row[0]:
            terms += [n for n in row[0].split(",") if n.strip()]
    terms += _read_list(TERMS_FILE)
    return terms


def _read_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def collect(paths: list[Path], out_dir: Path) -> list[tuple[Path, Path]]:
    """(source, destination) pairs; folders are walked, scrubbed copies skipped."""
    pairs = []
    out_res = out_dir.resolve()
    for p in paths:
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if (f.is_file() and f.suffix.lower() in SUPPORTED
                        and ".scrubbed." not in f.name and out_res not in f.resolve().parents):
                    rel = f.relative_to(p)
                    pairs.append((f, out_dir / p.name / rel.parent /
                                  f"{f.stem}.scrubbed{f.suffix}"))
        elif p.is_file():
            if p.suffix.lower() not in SUPPORTED:
                raise SystemExit(f"Unsupported file type: {p.name} "
                                 f"(supported: {', '.join(sorted(SUPPORTED))})")
            pairs.append((p, out_dir / f"{p.stem}.scrubbed{p.suffix}"))
        else:
            raise SystemExit(f"Not found: {p}")
    return pairs


def scrub_file(src: Path, dst: Path | None, sc: Scrubber) -> Result:
    res = Result(src, dst)
    if dst:
        dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        HANDLERS[src.suffix.lower()](src, dst, sc, res)
    except Exception as exc:              # one bad file must not stop the batch
        res.failed = True
        res.warnings.append(f"error: {exc.__class__.__name__}: {exc}")
    res.written = bool(dst) and not res.failed and dst.exists()
    return res


def report(results: list[Result], show: bool) -> None:
    for r in results:
        mark = "FAILED" if r.failed else ("ok" if r.written else "checked")
        print(f"[{mark}] {r.src}")
        if r.written:
            print(f"   -> {r.dst}")
        if r.tagger.counts:
            distinct = r.tagger.distinct()
            print("   " + ", ".join(f"{k} {n} ({distinct[k]} distinct)"
                                    for k, n in sorted(r.tagger.counts.items())))
        else:
            print("   nothing found")
        for w in r.warnings:
            print(f"   ! {w}")
        if show:
            for tag, value in r.tagger.found:
                print(f"     {tag:<10} {value!r}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Make scrubbed copies of documents "
                                 "(PDF, XLSX, CSV, DOCX, TXT/MD).")
    ap.add_argument("paths", nargs="+", type=Path, help="files or folders")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT,
                    help=f"output folder (default: {DEFAULT_OUT.relative_to(ROOT)})")
    ap.add_argument("--check", action="store_true", help="report only, write nothing")
    ap.add_argument("--show", action="store_true",
                    help="print each value found next to its tag (stays in this terminal)")
    ap.add_argument("--ner", action="store_true",
                    help=f"also find person names with the {NER_MODEL} model")
    ap.add_argument("--term", action="append", default=[],
                    help="extra name/word to always remove (repeatable)")
    ap.add_argument("--allow", action="append", default=[],
                    help="word never to remove, e.g. a bank name (repeatable)")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB,
                    help="database for owner_names (default: data/finance.db)")
    ap.add_argument("--threshold", type=float, default=0.4)
    args = ap.parse_args(argv)

    pairs = collect(args.paths, args.out)
    if not pairs:
        print("No supported files found.")
        return 0
    sc = Scrubber(terms=load_terms(args.db, args.term),
                  allow=_read_list(ALLOW_FILE) + args.allow,
                  ner=args.ner, threshold=args.threshold)
    results = [scrub_file(src, None if args.check else dst, sc) for src, dst in pairs]
    report(results, args.show)
    failed = sum(r.failed for r in results)
    print(f"\n{len(results) - failed} of {len(results)} file(s) "
          f"{'checked' if args.check else 'scrubbed'}"
          + (f", {failed} failed" if failed else "")
          + ("" if args.check else f" -> {args.out}"))
    print("Review a scrubbed copy before sharing it: no tool catches everything.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
