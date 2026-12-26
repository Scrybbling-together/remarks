from zipfile import ZipFile

import fitz
import pytest
from rmscene import (
    CrdtId,
    CrdtSequenceItem,
    SceneGlyphItemBlock,
    SceneLineItemBlock,
    read_blocks,
    scene_items as si,
    write_blocks,
)

from remarks.output.PdfFile import overlay_annotations
from remarks.remarks import process_document


@pytest.fixture
def annotated_pdf(tmp_path):
    with ZipFile("tests/in/multi-line highlights.rmn") as archive:
        archive.extractall(tmp_path)
    return next(tmp_path.glob("*.metadata"))


def export(metadata):
    output = metadata.parent / "out"
    process_document(metadata, "test", output)
    return fitz.open(output / "test _remarks.pdf")


@pytest.mark.pdf
def test_ink_in_top_left_margin_moves_text_and_highlights_together(annotated_pdf):
    rm_file = next(annotated_pdf.parent.glob("*/*.rm"))
    with rm_file.open("rb") as stream:
        blocks = list(read_blocks(stream))
    layer = next(b.parent_id for b in blocks if isinstance(b, SceneGlyphItemBlock))
    # At 226 dpi this mark starts 72 pt above the PDF, to its left.
    stroke = si.Line(
        color=si.PenColor.RED,
        tool=si.Pen.FINELINER_2,
        points=[si.Point(x, -226, 0, 0, 32, 128) for x in (-1130, -904)],
        thickness_scale=1.0,
        starting_length=0.0,
    )
    blocks.append(
        SceneLineItemBlock(
            parent_id=layer,
            item=CrdtSequenceItem(
                CrdtId(1, 100), CrdtId(0, 0), CrdtId(0, 0), 0, stroke
            ),
        )
    )
    with rm_file.open("wb") as stream:
        write_blocks(stream, blocks)

    with fitz.open(annotated_pdf.with_suffix(".pdf")) as source:
        original = source[0].search_for("suddenly")[0]
        center = source[0].rect.width / 2
    with export(annotated_pdf) as result:
        page = result[0]
        word = page.search_for("suddenly")[0]
        quads = [
            fitz.Quad(a.vertices) for a in page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT])
        ]
        assert any(word.tl + (5, 5) in quad.rect for quad in quads)
        assert word.y0 - original.y0 == pytest.approx(72, abs=0.1)
        assert word.x0 - original.x0 == pytest.approx(360 - center, abs=0.1)
        ink = next(d["rect"] for d in page.get_drawings() if d["rect"].y1 < 1)
        assert tuple(ink) == pytest.approx((0, 0, 72, 0), abs=0.1)


@pytest.mark.pdf
def test_source_link_survives_overlay(annotated_pdf):
    with fitz.open(annotated_pdf.with_suffix(".pdf")) as source:
        source[0].insert_link(
            {
                "kind": fitz.LINK_URI,
                "from": fitz.Rect(60, 64, 100, 85),
                "uri": "https://example.org/",
            }
        )
        source.saveIncr()

    with export(annotated_pdf) as result:
        assert result[0].get_links()[0]["uri"] == "https://example.org/"


@pytest.mark.pdf
def test_blank_source_retains_physical_page_size(annotated_pdf):
    with fitz.open() as source:
        page = source.new_page(width=300, height=430)
        source.xref_set_key(page.xref, "UserUnit", "2")
        source.save(annotated_pdf.with_suffix(".pdf"))

    with export(annotated_pdf) as result:
        page = result[0]
        assert page.rect.width == pytest.approx(600, abs=1)
        assert page.rect.height == pytest.approx(860, abs=1)
        first = next(page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT]))
        assert first.vertices[0] == pytest.approx((82.6, 145.7), abs=1)


@pytest.mark.pdf
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_crop_uses_displayed_coordinates(annotated_pdf, rotation):
    with fitz.open() as source:
        page = source.new_page(width=370, height=470)
        mark = fitz.Rect(53, 89, 80, 103)
        page.draw_rect(mark, color=None, fill=(0, 0, 1))
        page.insert_link(
            {"kind": fitz.LINK_URI, "from": mark, "uri": "https://example.org/"}
        )
        page.set_cropbox((17, 25, 317, 445))
        page.set_rotation(rotation)
        source.xref_set_key(page.xref, "UserUnit", "2")
        source.save(annotated_pdf.with_suffix(".pdf"))

    with fitz.open(annotated_pdf.with_suffix(".pdf")) as original:
        expected_size = original[0].rect
        expected_mark = original[0].get_links()[0]["from"]

    with export(annotated_pdf) as result:
        page = result[0]
        assert page.rotation == 0
        assert tuple(page.rect) == pytest.approx(tuple(expected_size), abs=1)
        mark = next(d["rect"] for d in page.get_drawings() if d["fill"] == (0, 0, 1))
        assert tuple(mark) == pytest.approx(tuple(expected_mark), abs=0.1)
        assert tuple(page.get_links()[0]["from"]) == pytest.approx(
            tuple(expected_mark), abs=0.1
        )
        first = next(page.annots(types=[fitz.PDF_ANNOT_HIGHLIGHT]))
        assert first.vertices[0] == pytest.approx(
            (expected_size.width / 2 - 217.37, 145.69), abs=0.1
        )


@pytest.mark.pdf
def test_expanded_margins_do_not_reveal_cropped_content():
    with fitz.open() as source, fitz.open() as ink:
        page = source.new_page(width=400, height=300)
        page.draw_rect((20, 100, 35, 110), fill=(1, 0, 0))
        page.draw_rect((60, 100, 75, 110), fill=(0, 0, 1))
        page.set_cropbox((50, 30, 350, 270))
        sheet = ink.new_page(width=340, height=260)
        sheet.draw_rect((4, 4, 12, 12), fill=(0, 1, 0))

        overlay_annotations(page, ink, (-190, -20, 340, 260))

        pixels = page.get_pixmap()
        assert pixels.pixel(15, 95) == (255, 255, 255)  # cropped red rectangle
        assert pixels.pixel(55, 95) == (0, 0, 255)  # visible PDF content
        assert pixels.pixel(8, 8) == (0, 255, 0)  # new ink
