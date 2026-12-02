"""scrub.py: redacted copies of PDF / XLSX / CSV / DOCX / TXT. Synthetic data only."""
import socket

import pytest

import scrub

pymupdf = pytest.importorskip("pymupdf")
docx = pytest.importorskip("docx")
openpyxl = pytest.importorskip("openpyxl")

NAME, PHONE, CARD = "BUDI SANTOSO", "081234567890", "4111111111111111"
AMOUNTS = ["1.250.000", "13,500,000.00", "02/10/2026"]


@pytest.fixture(scope="module")
def sc():
    return scrub.Scrubber(terms=["Siti Rahma"])


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Scrubbing must never touch the network."""
    def refuse(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _s(sc, text):
    return sc.scrub(text, scrub.Tagger())


@pytest.mark.parametrize("line,gone,kept", [
    ("BI-FAST DB / TRANSFER KE 008 BUDI SANTOSO M-BCA", [NAME], ["TRANSFER KE 008", "M-BCA"]),
    ("BI-FAST DB\nBIAYA TXN KE 008 BUDI SANTOSO M-BCA", [NAME], ["BIAYA TXN"]),
    ("SWITCHING DB / TRF QR KE 915 IBU YATI Kota Jakart", ["YATI"], ["Kota"]),
    ("TRSF E-BANKING DB\n0410/FTSCY/WS00001\n120000.00\ncatatan arisan\nANDI WIJAYA",
     ["ANDI", "arisan"], ["120000.00"]),
    ("KARTU KREDIT/PL\n0100 BCA CARD 4111111111111111 BUDI SANTOSO", [CARD, NAME], ["BCA CARD"]),
    ("KR OTOMATIS\nNTRF@1000000001 @ @PT MAJU JAYA", ["1000000001", "MAJU"], ["KR OTOMATIS"]),
    ("TRSF E-BANKING DB\n0610/FTFVA/WS00001\n70001/GOPAY TOPUP\n081234567890",
     [PHONE], ["GOPAY TOPUP"]),
    ("Nama: Andi Wijaya, alamat Jl. Kemang Raya No. 5 RT 002", ["Andi", "Kemang"], ["Nama:"]),
    ("Kepada Yth. Ibu Dewi Lestari, tagihan Rp 9.687.566", ["Dewi"], ["Rp 9.687.566"]),
    ("NIK 3174054507900001 NPWP 12.345.678.9-012.345", ["3174054507900001", "12.345.678"],
     ["NIK", "NPWP"]),
    ("email budi@contoh.co.id hp +62 812-3456-7890", ["budi@", "812-3456"], ["email"]),
    ("Kartu 4111 11XX XXXX 1111 Rp 1.250.000", ["11XX"], ["Rp 1.250.000"]),
    ("no rek: 123 456 789", ["123 456 789"], ["no rek"]),
    ("Transfer ke Siti Rahma 500.000", ["Siti"], ["500.000"]),     # known name (--term)
])
def test_rules(sc, line, gone, kept):
    out = _s(sc, line)
    for g in gone:
        assert g not in out
    for k in kept:
        assert k in out


@pytest.mark.parametrize("text", [
    "13,500,000.00", "1.250.000", "02/10/2026", "Rp 15.000.000.000",
    "TRANSAKSI DEBIT / TGL: 0902 QR 914 00000.00Warung Sate", "TOKOPEDIA", "BIAYA ADM",
])
def test_amounts_dates_merchants_kept(sc, text):
    assert _s(sc, text) == text


def test_same_value_same_tag(sc):
    tg = scrub.Tagger()
    a = sc.scrub("TRANSFER KE 008 BUDI SANTOSO", tg)
    b = sc.scrub("TRANSFER DR 008 Budi  Santoso", tg)
    c = sc.scrub("TRANSFER KE 008 ANDI WIJAYA", tg)
    assert a.endswith("[NAME_1]") and b.endswith("[NAME_1]") and c.endswith("[NAME_2]")
    assert tg.counts["NAME"] == 3 and tg.distinct()["NAME"] == 2


def test_allow_list(sc):
    allowing = scrub.Scrubber(allow=["PT MAJU JAYA"])
    assert "MAJU" in _s(allowing, "@ @PT MAJU JAYA")


# ---- files -----------------------------------------------------------------------

def _make_pdf(path, password=None):
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in ["Nama: Budi Santoso", "No. Rekening: 1234567890",
                 "02/10/2026 TRANSFER KE 008 SITI RAHMA M-BCA 1.250.000",
                 f"Kartu {CARD} 13,500,000.00", f"HP {PHONE}"]:
        page.insert_text((72, y), line, fontsize=10)
        y += 18
    doc.set_metadata({"author": "Budi Santoso", "title": "Rekening Budi"})
    if password:
        doc.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=password,
                 user_pw=password)
    else:
        doc.save(path)


def test_pdf_text_is_removed_not_covered(sc, tmp_path):
    src, dst = tmp_path / "s.pdf", tmp_path / "out" / "s.scrubbed.pdf"
    _make_pdf(src)
    res = scrub.scrub_file(src, dst, sc)
    assert res.written and not res.failed, res.warnings
    out = pymupdf.open(dst)
    text = "".join(p.get_text() for p in out)
    for secret in ["Budi", "1234567890", "SITI", "RAHMA", CARD, PHONE]:
        assert secret not in text
    for kept in ["1.250.000", "13,500,000.00", "02/10/2026", "TRANSFER KE 008"]:
        assert kept in text
    assert not (out.metadata.get("author") or "")
    assert not any(r.startswith("verify") for r in res.warnings)
    assert src.read_bytes()[:4] == b"%PDF"            # original untouched


def test_encrypted_pdf_uses_env_password(sc, tmp_path, monkeypatch):
    src = tmp_path / "e.pdf"
    _make_pdf(src, password="rahasia")
    monkeypatch.setenv("PFA_PDF_PASSWORD", "salah")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    bad = scrub.scrub_file(src, tmp_path / "e1.pdf", sc)
    assert bad.failed and not (tmp_path / "e1.pdf").exists()
    monkeypatch.setenv("PFA_PDF_PASSWORD", "rahasia")
    ok = scrub.scrub_file(src, tmp_path / "e2.pdf", sc)
    assert ok.written
    assert "Budi" not in "".join(p.get_text() for p in pymupdf.open(tmp_path / "e2.pdf"))


def test_csv_cells_and_labels(sc, tmp_path):
    src = tmp_path / "s.csv"
    src.write_text(
        'Date,Description,Amount,,Balance\n'
        '02/10/2026,"BI-FAST DB\nTRANSFER KE 008 BUDI SANTOSO M-BCA","1,000,000.00",DB,"9,775,500.00"\n'
        'Nama,Telp\nAndi Wijaya,0812 9999 1111\n', encoding="utf-8")
    dst = tmp_path / "o.csv"
    res = scrub.scrub_file(src, dst, sc)
    out = dst.read_text(encoding="utf-8")
    assert "BUDI" not in out and "Andi" not in out and "9999" not in out
    assert '"1,000,000.00"' in out and "9,775,500.00" in out and "TRANSFER KE 008" in out
    assert res.tagger.counts["NAME"] == 2 and res.tagger.counts["PHONE"] == 1


def test_xlsx_cells_labels_numbers_and_properties(sc, tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budi Santoso"
    ws.append(["Nama", "No Rekening", "Jumlah"])
    ws.append(["Dewi Lestari", 1234567890, 2_500_000])
    ws.append(["Anak", "0987654321", 15_000_000_000])
    ws["E1"] = "Transfer ke Siti Rahma"
    ws["F1"] = 6281234567890                         # phone stored as a number
    ws["G1"] = "=C2*2"
    wb.properties.creator = "Budi Santoso"
    src, dst = tmp_path / "s.xlsx", tmp_path / "o.xlsx"
    wb.save(src)
    res = scrub.scrub_file(src, dst, scrub.Scrubber(terms=["Siti Rahma", "Budi Santoso"]))
    out = openpyxl.load_workbook(dst)
    ws = out.worksheets[0]
    values = [c.value for row in ws.iter_rows() for c in row]
    flat = " ".join(map(str, values))
    for secret in ["Dewi", "1234567890", "0987654321", "Siti", "6281234567890"]:
        assert secret not in flat
    assert 2_500_000 in values and 15_000_000_000 in values      # amounts kept
    assert ws["G1"].value == "=C2*2"
    assert "Budi" not in ws.title and "Budi" not in (out.properties.creator or "")
    assert any("formula" in w for w in res.warnings)


def test_docx_runs_tables_headers_and_properties(sc, tmp_path):
    d = docx.Document()
    p = d.add_paragraph("Transfer ke ")
    p.add_run("Siti").bold = True
    p.add_run(" Rahma via HP 0812-3456-7890 sebesar Rp 1.250.000")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Nama", "No. rek"
    t.cell(1, 0).text, t.cell(1, 1).text = "Kepada Yth. Ibu Dewi Lestari", "no rek: 1234567890"
    d.sections[0].header.paragraphs[0].text = "Email budi@contoh.co.id"
    d.core_properties.author = "Budi Santoso"
    src, dst = tmp_path / "s.docx", tmp_path / "o.docx"
    d.save(src)
    res = scrub.scrub_file(src, dst, sc)
    out = docx.Document(dst)
    body = "\n".join(p.text for p in out.paragraphs)
    cells = " ".join(c.text for row in out.tables[0].rows for c in row.cells)
    header = out.sections[0].header.paragraphs[0].text
    assert "Siti" not in body and "Rahma" not in body and "3456" not in body
    assert "Rp 1.250.000" in body and body.startswith("Transfer ke [NAME_")
    assert "Dewi" not in cells and "1234567890" not in cells
    assert "budi@" not in header and not out.core_properties.author
    assert res.tagger.counts["NAME"] >= 2


def test_check_mode_writes_nothing(tmp_path, capsys):
    src = tmp_path / "in" / "a.txt"
    src.parent.mkdir()
    src.write_text("TRANSFER KE 008 BUDI SANTOSO\n", encoding="utf-8")
    out = tmp_path / "out"
    assert scrub.main([str(src.parent), "--out", str(out), "--check", "--db", str(tmp_path / "x.db")]) == 0
    assert not out.exists()
    assert "NAME 1 (1 distinct)" in capsys.readouterr().out


def test_folder_keeps_structure_and_skips_outputs(tmp_path):
    inbox = tmp_path / "inbox"
    (inbox / "bca").mkdir(parents=True)
    (inbox / "bca" / "a.txt").write_text("HP 081234567890", encoding="utf-8")
    (inbox / "bca" / "a.scrubbed.txt").write_text("old", encoding="utf-8")
    (inbox / "photo.jpg").write_bytes(b"x")
    pairs = scrub.collect([inbox], tmp_path / "out")
    assert pairs == [(inbox / "bca" / "a.txt", tmp_path / "out" / "inbox" / "bca" / "a.scrubbed.txt")]


def test_owner_names_from_profile(seeded_db_path, seeded_conn):
    seeded_conn.execute("INSERT INTO family_profile (key, value) VALUES ('owner_names', 'Budi Santoso, Siti Rahma')")
    seeded_conn.commit()
    assert {"Budi Santoso", " Siti Rahma"} <= set(scrub.load_terms(seeded_db_path))


def test_ftscy_amount_kept_and_digit_led_notes(sc):
    out = _s(sc, "TRSF E-BANKING DB\n0410/FTSCY/WS00001\n12345.67\nARISAN WARGA KITA")
    assert "12345.67" in out and "ARISAN" not in out      # amount is not a phone
    out = _s(sc, "TRSF E-BANKING DB\n0410/FTSCY/WS00001\n1500000.00\n1X2\nANDI BUDI WIJAYA")
    assert "ANDI" not in out and "1500000.00" in out


@pytest.mark.parametrize("text", [
    "Pemilik Kartu Utama\nBUDI SANTOSO\nNomor Kartu Utama (Primary)\n4111 11** **** 1111",
    "Pemegang Kartu\nBUDI SANTOSO\nNomor Kartu",
    "Cardholder Name: BUDI SANTOSO",
    "Nama Pemegang Kartu\nBudi Santoso",
])
def test_card_statement_holder_on_next_line(sc, text):
    out = _s(sc, text)
    assert "BUDI" not in out.upper() and "SANTOSO" not in out.upper()
    assert "Nomor Kartu" in out or "Kartu" not in text.split("\n")[-1]


def test_card_statement_pdf_holder_removed(sc, tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate(["Total Tagihan", "Rp. 1,234,567.00", "Pemilik Kartu Utama",
                              "BUDI SANTOSO", "Nomor Kartu Utama (Primary)", "4111 11** **** 1111"]):
        page.insert_text((72, 72 + 18 * i), line, fontsize=10)
    src, dst = tmp_path / "cc.pdf", tmp_path / "cc.scrubbed.pdf"
    doc.save(src)
    assert scrub.scrub_file(src, dst, sc).written
    text = pymupdf.open(dst)[0].get_text()
    assert "BUDI" not in text and "SANTOSO" not in text and "11**" not in text
    assert "Rp. 1,234,567.00" in text and "Nomor Kartu Utama" in text


def test_holder_above_masked_card_in_transaction_table(sc):
    out = _s(sc, "Pembayaran Kartu Kredit\n1,234,567.00 CR\nBUDI SANTOSO\n411111******1111\n05 Nov 2026")
    assert "SANTOSO" not in out and "1,234,567.00 CR" in out and "05 Nov 2026" in out


def test_boilerplate_after_card_labels_kept(sc):
    text = "Pemegang Kartu wajib membayar tagihan Kartu Kredit Jenius tepat waktu."
    assert _s(sc, text) == text
    assert "Jenius" in _s(sc, "Pemilik Kartu\nJenius Visa")


def test_holder_after_card_brand_word(sc):
    out = _s(sc, "1,234,567.00 CR\nx-Card BUDISANTOSO\n411111******1111\n05 Nov 2026")
    assert "BUDISANTOSO" not in out and "x-Card" in out and "05 Nov 2026" in out
