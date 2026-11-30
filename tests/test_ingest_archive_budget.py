"""Decompression budget for office files ingested by scripts/ingest_documents.py.

Contract for a later fix (these tests fail while the budget is missing):

* The documented command
  ``python scripts/ingest_documents.py --docs <dir> --output <dir>``
  must keep ingesting an ordinary xlsx, docx, and pptx, including an xlsx
  whose worksheet XML is ``MUST_ACCEPT_UNCOMPRESSED`` bytes.
* It must refuse an xlsx, docx, or pptx when the sum of the zip members'
  uncompressed sizes is greater than ``MUST_REJECT_UNCOMPRESSED``, and it
  must do so before those members are inflated. ``MAX_CHARS`` truncates text
  only after that inflation and is not this budget.
* The same budget applies to every member the xlsx path reads (each
  ``xl/worksheets/sheetN.xml`` and ``xl/sharedStrings.xml``), to the docx
  package passed to python-docx, and to the pptx package passed to
  python-pptx.
* A central-directory or local-header uncompressed size that understates the
  deflate stream must not bypass the budget. Peak memory may grow by about
  the reject threshold while the reader stops, and must not grow with the
  real uncompressed size.
* Refusing a package must leave the submitted file bytes unchanged.

Run (Linux, repository root):

    python -m unittest discover -s tests -p test_ingest_archive_budget.py -v
"""
from __future__ import annotations

import io
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INGEST = ROOT / "scripts" / "ingest_documents.py"

# An xlsx of this uncompressed size still has to be ingested. Pinning the
# floor stops a fix that rejects every office file.
MUST_ACCEPT_UNCOMPRESSED = 16 * 1024 * 1024
# Above this declared total, members must not be inflated.
MUST_REJECT_UNCOMPRESSED = 48 * 1024 * 1024
# Header-only checks miss a stream that is larger than its declared size.
# Inflation may stop at the reject threshold; it must not track the real size.
LYING_UNCOMPRESSED = 96 * 1024 * 1024
LYING_DECLARED_SIZE = 128
HONEST_RSS_SLACK = 8 * 1024 * 1024
LYING_RSS_SLACK = MUST_REJECT_UNCOMPRESSED + 8 * 1024 * 1024
MAX_REJECTION_OUTPUT_BYTES = 256 * 1024
MAX_REJECTION_TEXT_CHARS = 1000

CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _vmhwm_bytes() -> int:
    """Peak resident set of this process from /proc/self/status.

    The unit token is read from that file. ru_maxrss is not used: on this
    kernel a child can report a high-water mark inherited from its parent.
    """
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmHWM:"):
            _, value, unit = line.split()
            if unit != "kB":
                raise RuntimeError(f"unexpected VmHWM unit {unit}")
            return int(value) * 1024
    raise RuntimeError("VmHWM missing from /proc/self/status")


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members:
            archive.writestr(name, data)
    return buffer.getvalue()


def _content_types(overrides: list[tuple[str, str]]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<Types xmlns="{CT_NS}">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
    ]
    for part, content_type in overrides:
        lines.append(f'<Override PartName="{part}" ContentType="{content_type}"/>')
    lines.append("</Types>")
    return "\n".join(lines).encode()


def _rels(relationships: list[tuple[str, str, str]]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<Relationships xmlns="{REL_NS}">',
    ]
    for rel_id, rel_type, target in relationships:
        lines.append(f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target}"/>')
    lines.append("</Relationships>")
    return "\n".join(lines).encode()


def _sheet_xml(text: bytes) -> bytes:
    prefix = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{SHEET_NS}"><sheetData><row r="1">'
        '<c r="A1" t="inlineStr"><is><t>'
    ).encode()
    suffix = b"</t></is></c></row></sheetData></worksheet>"
    return prefix + text + suffix


def _shared_strings_xml(text: bytes) -> bytes:
    prefix = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<sst xmlns="{SHEET_NS}" count="1" uniqueCount="1"><si><t>'
    ).encode()
    return prefix + text + b"</t></si></sst>"


def _xlsx(sheets: list[bytes], shared: bytes | None = None) -> bytes:
    overrides = [
        (
            "/xl/workbook.xml",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        )
    ]
    members: list[tuple[str, bytes]] = [
        ("xl/workbook.xml", b"<workbook/>"),
    ]
    for index, sheet in enumerate(sheets, 1):
        name = f"xl/worksheets/sheet{index}.xml"
        overrides.append(
            (
                "/" + name,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
            )
        )
        members.append((name, sheet))
    if shared is not None:
        members.append(("xl/sharedStrings.xml", shared))
    members.insert(0, ("[Content_Types].xml", _content_types(overrides)))
    return _zip_bytes(members)


def _docx(text: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    ).encode()
    return _zip_bytes(
        [
            (
                "[Content_Types].xml",
                _content_types(
                    [
                        (
                            "/word/document.xml",
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                        )
                    ]
                ),
            ),
            (
                "_rels/.rels",
                _rels(
                    [
                        (
                            "rId1",
                            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
                            "word/document.xml",
                        )
                    ]
                ),
            ),
            ("word/document.xml", document),
        ]
    )


def _real_pptx(text: str) -> bytes:
    """A package python-pptx can build and ingest_documents can read back."""
    from pptx import Presentation
    from pptx.util import Inches

    buffer = io.BytesIO()
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
    box.text_frame.text = text
    presentation.save(buffer)
    return buffer.getvalue()


def _pptx(text: str) -> bytes:
    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'
    ).encode()
    slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
        "<p:sp><p:nvSpPr><p:cNvPr id=\"2\" name=\"T\"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
        "<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>"
        f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>"
    ).encode()
    return _zip_bytes(
        [
            (
                "[Content_Types].xml",
                _content_types(
                    [
                        (
                            "/ppt/presentation.xml",
                            "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
                        ),
                        (
                            "/ppt/slides/slide1.xml",
                            "application/vnd.openxmlformats-officedocument.presentationml.slide+xml",
                        ),
                    ]
                ),
            ),
            (
                "_rels/.rels",
                _rels(
                    [
                        (
                            "rId1",
                            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
                            "ppt/presentation.xml",
                        )
                    ]
                ),
            ),
            ("ppt/presentation.xml", presentation),
            (
                "ppt/_rels/presentation.xml.rels",
                _rels(
                    [
                        (
                            "rId1",
                            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide",
                            "slides/slide1.xml",
                        )
                    ]
                ),
            ),
            ("ppt/slides/slide1.xml", slide),
        ]
    )


def _understate_uncompressed_size(blob: bytes, member: str, fake_size: int) -> bytes:
    """Rewrite local and central uncompressed sizes without touching the stream."""
    raw = bytearray(blob)
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        info = archive.getinfo(member)
        if info.flag_bits & 0x8:
            raise RuntimeError(f"{member} uses a data descriptor")
        if info.header_offset + 26 > len(raw) or raw[info.header_offset : info.header_offset + 4] != b"PK\x03\x04":
            raise RuntimeError(f"local header missing for {member}")
        struct.pack_into("<I", raw, info.header_offset + 22, fake_size)
    eocd = raw.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("EOCD missing")
    cd_size, cd_offset = struct.unpack_from("<II", raw, eocd + 12)
    position = cd_offset
    end = cd_offset + cd_size
    wanted = member.encode("utf-8")
    found = False
    while position < end:
        if raw[position : position + 4] != b"PK\x01\x02":
            raise RuntimeError("central directory signature missing")
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, position + 28)
        name = bytes(raw[position + 46 : position + 46 + name_len])
        if name == wanted:
            struct.pack_into("<I", raw, position + 24, fake_size)
            found = True
        position += 46 + name_len + extra_len + comment_len
    if not found:
        raise RuntimeError(f"{member} not in central directory")
    return bytes(raw)


def _probe() -> int:
    docs = sys.argv[2]
    output = sys.argv[3]
    sys.argv = ["ingest_documents.py", "--docs", docs, "--output", output]
    code = 0
    try:
        import runpy

        runpy.run_path(str(INGEST), run_name="__main__")
    except SystemExit as exc:
        code = 0 if exc.code is None else int(exc.code)
    print(f"PROBE_RESULT exit={code} rss={_vmhwm_bytes()}")
    return 0


class IngestResult:
    def __init__(self, rss_bytes: int, exit_code: int, statuses: list[str], text: str, largest_output: int):
        self.rss_bytes = rss_bytes
        self.exit_code = exit_code
        self.statuses = statuses
        self.text = text
        self.largest_output = largest_output


def _snapshot_output(output: Path) -> tuple[list[str], str, int]:
    manifest = output / "multimodal_manifest.json"
    statuses: list[str] = []
    if manifest.is_file():
        report = json.loads(manifest.read_text(encoding="utf-8"))
        statuses = [source["status"] for source in report["sources"]]
    chunks: list[str] = []
    for path in sorted(output.glob("DOC-*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for unit in document.get("units", []):
            chunks.append(unit.get("text", ""))
    sizes = [path.stat().st_size for path in output.rglob("*") if path.is_file()]
    return statuses, "".join(chunks), max(sizes, default=0)


def _run_ingest(docs: Path) -> IngestResult:
    with tempfile.TemporaryDirectory() as output_dir:
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe", str(docs), output_dir],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        line = next((item for item in completed.stdout.splitlines() if item.startswith("PROBE_RESULT ")), "")
        if completed.returncode != 0 or not line:
            raise AssertionError(
                "ingestion probe did not finish\n"
                f"returncode={completed.returncode}\nstdout={completed.stdout}\nstderr={completed.stderr}"
            )
        fields = dict(part.split("=", 1) for part in line.split()[1:])
        statuses, text, largest = _snapshot_output(Path(output_dir))
        return IngestResult(int(fields["rss"]), int(fields["exit"]), statuses, text, largest)


class ArchiveDecompressionBudgetTests(unittest.TestCase):
    def _ingest_file(self, name: str, blob: bytes) -> tuple[IngestResult, bytes]:
        with tempfile.TemporaryDirectory() as docs_dir:
            path = Path(docs_dir) / name
            path.write_bytes(blob)
            before = path.read_bytes()
            result = _run_ingest(Path(docs_dir))
            self.assertEqual(path.read_bytes(), before, "ingestion changed the submitted file")
            self.assertEqual([path.name], [item.name for item in Path(docs_dir).iterdir()])
            return result, before

    def _assert_refused_without_full_inflate(self, name: str, blob: bytes, control_blob: bytes, slack: int) -> None:
        control, _ = self._ingest_file(name, control_blob)
        bomb, _ = self._ingest_file(name, blob)
        grew = bomb.rss_bytes - control.rss_bytes
        self.assertLess(
            grew,
            slack,
            f"{name} inflated before refusal: rss grew by {grew} bytes "
            f"(control={control.rss_bytes}, bomb={bomb.rss_bytes}, slack={slack}); "
            f"statuses={bomb.statuses} text_chars={len(bomb.text)}",
        )
        self.assertNotIn("PARTIAL_TRUNCATED", bomb.statuses)
        self.assertLess(len(bomb.text), MAX_REJECTION_TEXT_CHARS)
        self.assertLess(bomb.largest_output, MAX_REJECTION_OUTPUT_BYTES)

    def test_memory_probe_tracks_child_allocation(self) -> None:
        """The peak used below is the child process, not the parent that built the file."""
        script = (
            "from pathlib import Path\n"
            "for line in Path('/proc/self/status').read_text().splitlines():\n"
            "    if line.startswith('VmHWM:'):\n"
            "        value, unit = line.split()[1:]\n"
            "        assert unit == 'kB'\n"
            "        print(int(value) * 1024)\n"
        )
        small = subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True)
        big_script = "b=bytearray(32*1024*1024)\nfor i in range(0, len(b), 4096):\n    b[i]=1\n" + script
        big = subprocess.run([sys.executable, "-c", big_script], check=True, capture_output=True, text=True)
        grew = int(big.stdout.strip()) - int(small.stdout.strip())
        self.assertGreater(grew, 16 * 1024 * 1024)

    def test_small_office_packages_still_ingest(self) -> None:
        cases = {
            "note.docx": _docx("alpha-marker"),
            "deck.pptx": _real_pptx("beta-marker"),
            "book.xlsx": _xlsx([_sheet_xml(b"gamma-marker")]),
        }
        with tempfile.TemporaryDirectory() as docs_dir:
            root = Path(docs_dir)
            originals = {}
            for name, blob in cases.items():
                path = root / name
                path.write_bytes(blob)
                originals[name] = blob
            result = _run_ingest(root)
            for name, blob in originals.items():
                self.assertEqual((root / name).read_bytes(), blob)
            text = result.text
            self.assertIn("alpha-marker", text)
            self.assertIn("beta-marker", text)
            self.assertIn("gamma-marker", text)
            self.assertNotIn("EXTRACTION_FAILED", result.statuses)

    def test_xlsx_under_budget_is_still_ingested(self) -> None:
        payload = b"M" * MUST_ACCEPT_UNCOMPRESSED
        blob = _xlsx([_sheet_xml(payload)])
        sizes = _member_sizes_from_blob(blob)
        self.assertGreater(sizes["xl/worksheets/sheet1.xml"][0], MUST_ACCEPT_UNCOMPRESSED)
        self.assertLess(sizes["xl/worksheets/sheet1.xml"][0], MUST_REJECT_UNCOMPRESSED)
        result, _ = self._ingest_file("under.xlsx", blob)
        self.assertNotIn("EXTRACTION_FAILED", result.statuses)
        self.assertIn("M", result.text)
        self.assertGreater(len(result.text), 1000)

    def test_xlsx_worksheet_over_budget_is_not_inflated(self) -> None:
        bomb = _xlsx([_sheet_xml(b"W" * MUST_REJECT_UNCOMPRESSED)])
        control = _xlsx([_sheet_xml(b"W")])
        declared = _member_sizes_from_blob(bomb)["xl/worksheets/sheet1.xml"][0]
        self.assertGreater(declared, MUST_REJECT_UNCOMPRESSED)
        self._assert_refused_without_full_inflate("sheet.xlsx", bomb, control, HONEST_RSS_SLACK)

    def test_xlsx_shared_strings_over_budget_is_not_inflated(self) -> None:
        sheet = _sheet_xml_shared_index()
        bomb = _xlsx([sheet], _shared_strings_xml(b"S" * MUST_REJECT_UNCOMPRESSED))
        control = _xlsx([sheet], _shared_strings_xml(b"S"))
        declared = _member_sizes_from_blob(bomb)["xl/sharedStrings.xml"][0]
        self.assertGreater(declared, MUST_REJECT_UNCOMPRESSED)
        self._assert_refused_without_full_inflate("shared.xlsx", bomb, control, HONEST_RSS_SLACK)

    def test_xlsx_member_sum_over_budget_is_not_inflated(self) -> None:
        # Each worksheet is under the reject threshold. The sum is over it.
        one = 20 * 1024 * 1024
        bomb = _xlsx([_sheet_xml(b"A" * one), _sheet_xml(b"B" * one), _sheet_xml(b"C" * one)])
        control = _xlsx([_sheet_xml(b"A"), _sheet_xml(b"B"), _sheet_xml(b"C")])
        sizes = _member_sizes_from_blob(bomb)
        sheets = [sizes[f"xl/worksheets/sheet{i}.xml"][0] for i in (1, 2, 3)]
        self.assertTrue(all(size < MUST_REJECT_UNCOMPRESSED for size in sheets))
        self.assertGreater(sum(sheets), MUST_REJECT_UNCOMPRESSED)
        self._assert_refused_without_full_inflate("sum.xlsx", bomb, control, HONEST_RSS_SLACK)

    def test_docx_over_budget_is_not_inflated(self) -> None:
        bomb = _docx("D" * MUST_REJECT_UNCOMPRESSED)
        control = _docx("D")
        declared = _member_sizes_from_blob(bomb)["word/document.xml"][0]
        self.assertGreater(declared, MUST_REJECT_UNCOMPRESSED)
        self._assert_refused_without_full_inflate("note.docx", bomb, control, HONEST_RSS_SLACK)

    def test_pptx_over_budget_is_not_inflated(self) -> None:
        bomb = _pptx("P" * MUST_REJECT_UNCOMPRESSED)
        control = _pptx("P")
        declared = _member_sizes_from_blob(bomb)["ppt/slides/slide1.xml"][0]
        self.assertGreater(declared, MUST_REJECT_UNCOMPRESSED)
        self._assert_refused_without_full_inflate("deck.pptx", bomb, control, HONEST_RSS_SLACK)

    def test_xlsx_lying_uncompressed_size_still_bounded(self) -> None:
        member = "xl/worksheets/sheet1.xml"
        honest = _xlsx([_sheet_xml(b"L" * LYING_UNCOMPRESSED)])
        blob = _understate_uncompressed_size(honest, member, LYING_DECLARED_SIZE)
        declared, compressed = _member_sizes_from_blob(blob)[member]
        self.assertEqual(declared, LYING_DECLARED_SIZE)
        self.assertGreater(compressed, 20_000)
        self.assertLess(compressed, MUST_ACCEPT_UNCOMPRESSED)
        control = _xlsx([_sheet_xml(b"L")])
        self._assert_refused_without_full_inflate("lie.xlsx", blob, control, LYING_RSS_SLACK)

    def test_docx_lying_uncompressed_size_still_bounded(self) -> None:
        member = "word/document.xml"
        blob = _understate_uncompressed_size(_docx("L" * LYING_UNCOMPRESSED), member, LYING_DECLARED_SIZE)
        declared, compressed = _member_sizes_from_blob(blob)[member]
        self.assertEqual(declared, LYING_DECLARED_SIZE)
        self.assertGreater(compressed, 20_000)
        control = _docx("L")
        self._assert_refused_without_full_inflate("lie.docx", blob, control, LYING_RSS_SLACK)

    def test_pptx_lying_uncompressed_size_still_bounded(self) -> None:
        member = "ppt/slides/slide1.xml"
        blob = _understate_uncompressed_size(_pptx("L" * LYING_UNCOMPRESSED), member, LYING_DECLARED_SIZE)
        declared, compressed = _member_sizes_from_blob(blob)[member]
        self.assertEqual(declared, LYING_DECLARED_SIZE)
        self.assertGreater(compressed, 20_000)
        control = _pptx("L")
        self._assert_refused_without_full_inflate("lie.pptx", blob, control, LYING_RSS_SLACK)


def _member_sizes_from_blob(blob: bytes) -> dict[str, tuple[int, int]]:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        return {info.filename: (info.file_size, info.compress_size) for info in archive.infolist()}


def _sheet_xml_shared_index() -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{SHEET_NS}"><sheetData><row r="1">'
        '<c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>'
    ).encode()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--probe":
        raise SystemExit(_probe())
    unittest.main()
