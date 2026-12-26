import logging
import os
import pathlib
import sys
import tempfile
import zipfile
from io import StringIO
from xml.etree import ElementTree

import fitz  # PyMuPDF
import pylibrm_lines
from pylibrm_lines import FailedToBuildTree
from rm_api.models import LocalDocument
from rmc.exporters.pdf import svg_to_pdf
from rmc.exporters.svg import set_device, set_dimensions_for_pdf, tree_to_svg

from .Document import Document
from .conversion.parsing import parse_rm_file
from .output.ObsidianMarkdownFile import ObsidianMarkdownFile
from .output.PdfFile import (
    add_error_annotation,
    apply_smart_highlight,
    overlay_annotations,
)
from .utils import (
    is_document,
    is_inserted_page,
    get_document_filetype,
    get_visible_name,
    get_ui_path,
    get_writable_tempdir,
)
from .warnings import scrybble_warning_tree_failed_to_build

REMARKS_TEMP_DIR = get_writable_tempdir()

pylibrm_lines.lib.set_permissive_mode(True)
if os.environ.get("REMARKS_LIBRM_DEBUG"):
    pylibrm_lines.set_debug_mode(True)
    pylibrm_lines.set_logger(lambda m: print(f"[librm INFO ] {m}"))
    pylibrm_lines.set_error_logger(
        lambda m: print(f"[librm ERROR] {m}", file=sys.stderr)
    )
    pylibrm_lines.set_debug_logger(
        lambda m: print(f"[librm DEBUG] {m}", file=sys.stderr)
    )


def run_remarks(input_dir: pathlib.Path, output_dir: pathlib.Path, device: str = None):
    if input_dir.name.endswith(".rmn") or input_dir.name.endswith(".rmdoc"):
        temp_dir = tempfile.mkdtemp(dir=REMARKS_TEMP_DIR)
        with zipfile.ZipFile(input_dir, "r") as zip_ref:
            zip_ref.extractall(temp_dir)
        input_dir = pathlib.Path(temp_dir)

    num_docs = sum(1 for _ in input_dir.glob("*.metadata"))

    if num_docs == 0:
        logging.warning(
            f'No .metadata files found in "{input_dir}". Are you sure you\'re running remarks on a valid xochitl-like directory? See: https://github.com/lucasrla/remarks#1-copy-remarkables-raw-document-files-to-your-computer'
        )
        sys.exit(1)

    logging.info(
        f'\nFound {num_docs} documents in "{input_dir}", will process them now',
    )

    for metadata_path in input_dir.glob("*.metadata"):
        if not is_document(metadata_path):
            continue

        doc_type = get_document_filetype(metadata_path)
        # Both "Quick Sheets" and "Notebooks" have doc_type="notebook"
        supported_types = ["pdf", "epub", "notebook"]

        doc_name = get_visible_name(metadata_path)

        if not doc_name:
            continue

        if doc_type in supported_types:
            logging.info(
                f'\nFile: "{doc_name} [type={doc_type}]" ({metadata_path.stem})'
            )

            in_device_dir = get_ui_path(metadata_path)
            relative_doc_path = pathlib.Path(f"{in_device_dir}/{doc_name}")

            process_document(
                metadata_path, relative_doc_path, output_dir, device=device
            )
        else:
            logging.info(
                f'\nFile skipped: "{doc_name}" ({metadata_path.stem}) due to unsupported filetype: {doc_type}. remarks only supports: {", ".join(supported_types)}'
            )

    logging.info(
        f'\nDone processing "{input_dir}"',
    )


def process_document(
    metadata_path: pathlib.Path,
    relative_doc_path: pathlib.Path,
    output_dir: pathlib.Path,
    device: str = None,
):
    document = Document(metadata_path)
    rmc_pdf_src = document.open_source_pdf()

    # Load doc with rm_api too
    document__new = LocalDocument.load_rmdoc(metadata_path.parent)

    obsidian_markdown = ObsidianMarkdownFile(document__new)

    for (
        page_uuid,
        page_idx,
        rm_annotation_file,
    ) in document.pages():
        logging.info(f"processing page {page_idx + 1}, {page_uuid}")
        page = rmc_pdf_src[page_idx]

        # Load the document with librm_lines for obsidian TODO: This is temporary implementation for obsidian only
        try:
            tree = pylibrm_lines.SceneTree.from_document(document__new, page_uuid)
        except FailedToBuildTree:
            # Handle the case where the scene tree could not be built for this page
            # We handle this early with librm_lines,
            # Cause if it can't read it, nothing else can
            # This removes the redundant part below,
            # which allows skipping straight into the rest of remarks process
            scrybble_warning_tree_failed_to_build.render_as_annotation(page)
            continue
        renderer = pylibrm_lines.Renderer(tree)

        # Add the text
        if renderer.paragraphs:
            obsidian_markdown.add_text(page_uuid, renderer.paragraphs)

        # Disable line output and grab glyph ranges
        renderer.config.use_whitelist = True
        renderer.config.follow_rules_in_json = True
        glyph_ranges = [
            glyph_range_info.glyph_range
            for layer in (renderer.layers or [])
            for glyph_range_info in layer.glyph_ranges
        ]
        obsidian_markdown.add_highlights(page_uuid, glyph_ranges)

        # Empty PDF pages still have a size. Only inserted sheets and
        # notebooks use the device profile. page.rect includes crop, rotation
        # and UserUnit, in the points seen by the reader.
        has_backing_pdf = document.doc_type in ("pdf", "epub") and not (
            document.pages_map and is_inserted_page(document.pages_map[page_idx])
        )
        if has_backing_pdf:
            set_dimensions_for_pdf(page.rect.width, page.rect.height)
        elif device:
            logging.info(f"Setting page dimensions based on device: {device}")
            set_device(device)
        else:
            logging.warning(
                f"Unknown device and no backing pdf: setting page size to RMPP (if this is incorrect, specify device with --device)"
            )
            set_device("RMPP")

        (ann_data, _), _ = parse_rm_file(rm_annotation_file)
        temp_pdf = tempfile.NamedTemporaryFile(
            suffix=".pdf", mode="w", delete=False, dir=REMARKS_TEMP_DIR
        )
        origin = fitz.Point(0, 0)
        try:
            svg = StringIO()
            tree_to_svg(ann_data["scene_tree"], svg)
            svg_to_pdf(svg, temp_pdf)
            with fitz.open(temp_pdf.name) as svg_pdf:
                if has_backing_pdf:
                    # Use the actual SVG bounds, including text anchors and
                    # margin strokes. Only the opening tag is needed.
                    svg.seek(0)
                    _, root = next(ElementTree.iterparse(svg, events=["start"]))
                    view_box = tuple(map(float, root.attrib["viewBox"].split()))
                    origin = overlay_annotations(page, svg_pdf, view_box)
                else:
                    rmc_pdf_src.insert_pdf(svg_pdf, start_at=page_idx)
                    rmc_pdf_src.delete_page(page_idx + 1)
        except AttributeError:
            add_error_annotation(page)
        finally:
            temp_pdf.close()
            os.remove(temp_pdf.name)

        if ann_data:
            for highlight in ann_data["highlights"]:
                apply_smart_highlight(
                    rmc_pdf_src[page_idx], highlight, origin.x, origin.y
                )

    output_pdf_path = output_dir / f"{relative_doc_path} _remarks.pdf"
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    rmc_pdf_src.ez_save(output_pdf_path, garbage=4)

    output_obsidian_path = output_dir / f"{relative_doc_path}"
    obsidian_markdown.save(output_obsidian_path)
