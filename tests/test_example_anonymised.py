"""The BOQ example pack is anonymised, checked by an allowlist that needs no secret and names nothing.

Every word of the pack (file paths, JSON and Markdown text, the workbook's sheet titles, cell text and document
properties, and the question set) must be in the committed vocabulary example/vocabulary.txt of generic
bill-of-quantities words, units and design type-code letters. A name, place or reference is a word the vocabulary does
not hold, so it fails here; the tests below inject made-up words into a copy of the pack to show that.
"""

import io
import json
import re
import shutil
import zipfile
from pathlib import Path

import openpyxl
import pytest

from .test_example_provenance import _pack_script

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "example"
VOCABULARY = EXAMPLE / "vocabulary.txt"


def _pack_copy(tmp_path: Path) -> Path:
    """A copy of the pack (data folder and question set); returns the copy's data folder."""
    shutil.copytree(EXAMPLE / "data", tmp_path / "example" / "data")
    shutil.copy(EXAMPLE / "questions.json", tmp_path / "example" / "questions.json")
    return tmp_path / "example" / "data"


def test_every_word_of_the_pack_is_in_the_vocabulary_and_every_entry_is_used():
    assert _pack_script().vocabulary_problems(EXAMPLE / "data", VOCABULARY) == []


def test_the_vocabulary_is_one_sorted_lower_case_word_per_line():
    lines = [x for x in VOCABULARY.read_text(encoding="utf-8").splitlines() if x and not x.startswith("#")]
    assert len(lines) > 500
    assert lines == sorted(set(lines))
    assert all(re.fullmatch(r"[^\W\d_]+", w) and w == w.lower() for w in lines)


def test_the_check_reads_cells_sheet_titles_properties_json_and_markdown():
    places = [w for w, _ in _pack_script().pack_texts(EXAMPLE / "data")]
    assert {"data/files/boq/boq.xlsx", "data/findings.json", "data/SOURCE.md", "questions.json"} <= set(places)
    book = [w for w in places if w.startswith("data/files/boq/boq.xlsx: ")]
    assert any("sheet title" in k for k in book)
    assert any("docProps/core.xml" in k for k in book)
    assert any(re.search(r"Items!F\d+$", k) for k in book)


def _inject_json(data: Path, word: str) -> None:
    path = data / "findings.json"
    findings = json.loads(path.read_text(encoding="utf-8"))
    findings["note"] = word
    path.write_text(json.dumps(findings), encoding="utf-8")


def _inject_markdown(data: Path, word: str) -> None:
    with (data / "SOURCE.md").open("a", encoding="utf-8") as f:
        f.write(f"\nNote: {word}.\n")


def _inject_questions(data: Path, word: str) -> None:
    path = data.parent / "questions.json"
    qs = json.loads(path.read_text(encoding="utf-8"))
    qs["questions"][0]["question"] += f" ({word})"
    path.write_text(json.dumps(qs), encoding="utf-8")


def _save(wb, path: Path) -> None:
    """Saved, then normalised as the pack builder does (fixed document properties: no tool name or date)."""
    wb.save(path)
    path.write_bytes(_pack_script().normalised_workbook(path.read_bytes()))


def _inject_cell(data: Path, word: str) -> None:
    path = data / "files" / "boq" / "boq.xlsx"
    wb = openpyxl.load_workbook(path)
    ws = wb["Items"]
    ws.cell(row=2, column=6).value = f"{ws.cell(row=2, column=6).value}; {word} 300x600mm"
    _save(wb, path)


def _inject_sheet_title(data: Path, word: str) -> None:
    path = data / "files" / "boq" / "boq.xlsx"
    wb = openpyxl.load_workbook(path)
    wb.create_sheet(title=word.capitalize())
    _save(wb, path)


def _inject_property(data: Path, word: str) -> None:
    """A creator in the workbook's core document properties (the rest of the file unchanged)."""
    path = data / "files" / "boq" / "boq.xlsx"
    src = zipfile.ZipFile(io.BytesIO(path.read_bytes()))
    out = io.BytesIO()
    with src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            content = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                creator = f'<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">{word.capitalize()}</dc:creator>'
                content = content.replace(b"</cp:coreProperties>", creator.encode() + b"</cp:coreProperties>")
            z.writestr(info, content)
    path.write_bytes(out.getvalue())


def _inject_file_name(data: Path, word: str) -> None:
    (data / "files" / "boq" / f"{word}.txt").write_text("item\n", encoding="utf-8")


INJECTIONS = [
    _inject_json,
    _inject_markdown,
    _inject_questions,
    _inject_cell,
    _inject_sheet_title,
    _inject_property,
    _inject_file_name,
]


@pytest.mark.parametrize("inject", INJECTIONS, ids=lambda f: f.__name__.removeprefix("_inject_"))
@pytest.mark.parametrize("word", ["zorvanta", "qelmiradi"])
def test_a_word_outside_the_vocabulary_fails_the_check(tmp_path, inject, word):
    data = _pack_copy(tmp_path)
    inject(data, word)
    unknown = [p for p in _pack_script().vocabulary_problems(data, VOCABULARY) if "is not in" in p]
    assert [p.split(" is not in")[0] for p in unknown] == [f"word '{word}'"]


def test_a_copy_of_the_pack_passes_and_units_figures_and_sizes_are_not_words(tmp_path):
    data = _pack_copy(tmp_path)
    assert _pack_script().vocabulary_problems(data, VOCABULARY) == []
    with (data / "SOURCE.md").open("a", encoding="utf-8") as f:
        f.write("\n12.5 m² 3 m³ 4 mm² 300x600x8mm 2,225 1/2/A\n")
    assert _pack_script().vocabulary_problems(data, VOCABULARY) == []


def test_a_vocabulary_entry_the_pack_no_longer_uses_fails_the_check(tmp_path):
    vocab = tmp_path / "vocabulary.txt"
    vocab.write_text(VOCABULARY.read_text(encoding="utf-8") + "zorvanta\n", encoding="utf-8")
    problems = _pack_script().vocabulary_problems(EXAMPLE / "data", vocab)
    assert problems == ["vocabulary.txt entry 'zorvanta' is not used by the pack"]


def test_a_removed_vocabulary_entry_fails_the_check(tmp_path):
    vocab = tmp_path / "vocabulary.txt"
    kept = [x for x in VOCABULARY.read_text(encoding="utf-8").splitlines() if x not in ("concrete", "granite")]
    vocab.write_text("\n".join(kept) + "\n", encoding="utf-8")
    problems = _pack_script().vocabulary_problems(EXAMPLE / "data", vocab)
    assert [p.split(" is not in")[0] for p in problems] == ["word 'concrete'", "word 'granite'"]
