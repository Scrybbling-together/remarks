import json
import logging
import os
import pathlib
import sys
import tempfile
import zipfile

import fitz  # PyMuPDF
import pylibrm_lines
from pylibrm_lines import SceneTree, FailedToBuildTree
from rm_api.models import LocalDocument
from rmc.exporters.pdf import rm_to_pdf
import rmc.exporters.svg as svg_exporter
from rmc.exporters.svg import (
    build_anchor_pos,
    get_bounding_box,
    set_device,
    set_dimensions_for_pdf,
    rmc_config,
)
from rmc.exporters.svg import rm_to_svg

import rmc
from rmscene import SceneTree

from .Document import Document
from .conversion.parsing import parse_rm_file
from .metadata import ReMarkableAnnotationsFileHeaderVersion
from .output.ObsidianMarkdownFile import ObsidianMarkdownFile
from .output.PdfFile import apply_smart_highlight, add_error_annotation
from .utils import (
    is_document,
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

        # Get PDF page dimensions BEFORE parsing to ensure correct SCALE is used
        page_rotation = page.rotation
        page.set_rotation(0)
        w_bg, h_bg = page.cropbox.width, page.cropbox.height
        if int(page_rotation) in [90, 270]:
            w_bg, h_bg = h_bg, w_bg
        page.set_rotation(page_rotation)  # Restore rotation

        # Set SVG dimensions: use PDF dimensions if there's backing content,
        # otherwise use device setting for notebooks
        has_backing_pdf = page.get_contents()
        if has_backing_pdf:
            logging.info(
                f"Setting page dimensions based on pdf: {round(w_bg, 2)} x {round(h_bg, 2)}"
            )
            set_dimensions_for_pdf(w_bg, h_bg)
        elif device:
            logging.info(f"Setting page dimensions based on device: {device}")
            set_device(device)
        else:
            logging.warning(
                f"Unknown device and no backing pdf: setting page size to RMPP (if this is incorrect, specify device with --device)"
            )
            set_device("RMPP")

        (ann_data, has_ann_hl), version = parse_rm_file(rm_annotation_file)
        temp_pdf = tempfile.NamedTemporaryFile(
            suffix=".pdf", mode="w", delete=False, dir=REMARKS_TEMP_DIR
        )

        # This offset is used for smart highlights
        highlights_x_translation = 0
        try:

            # convert the pdf
            rm_to_pdf(rm_annotation_file, temp_pdf.name)

            svg_pdf = fitz.open(temp_pdf.name)

            # if the background page is not empty, need to merge svg on top of background page
            if has_backing_pdf:
                # w_bg, h_bg already calculated above
                # find the (top, right) coordinates of the svg
                anchor_pos = build_anchor_pos(ann_data["scene_tree"].root_text)
                # Convert PDF dimensions to screen coordinates for bounding box default
                # PDF uses points (72 DPI), screen uses device DPI; SCALE = 72/DPI
                # reMarkable uses center-top origin: x from -w/2 to w/2, y from 0 to h
                w_bg_screen = w_bg / rmc_config.scale
                h_bg_screen = h_bg / rmc_config.scale
                pdf_default_bounds = (-w_bg_screen / 2, w_bg_screen / 2, 0, h_bg_screen)
                x_min, x_max, y_min, y_max = get_bounding_box(
                    ann_data["scene_tree"].root, anchor_pos, default=pdf_default_bounds
                )
                x_shift, y_shift, w_svg, h_svg = (
                    rmc_config.xx(x_min),
                    rmc_config.yy(y_min),
                    rmc_config.xx(x_max - x_min + 1),
                    rmc_config.yy(y_max - y_min + 1),
                )

                # compute the width/height of a blank page that can contain both svg and background pdf
                width, height = max(w_svg, w_bg), max(h_svg, h_bg)
                # compute position of svg and background in the new_page
                # reMarkable (0,0) is at center-top of PDF page
                # SVG coordinates need to be positioned relative to this center-top origin
                x_svg, y_svg = 0, 0
                x_bg, y_bg = 0, 0

                if w_svg > w_bg:
                    x_bg = width / 2 - w_bg / 2 - (w_svg / 2 + x_shift)
                    # Highlights need to account for reMarkable's center-top origin: PDF center = w_bg/2
                    highlights_x_translation = x_bg + w_bg / 2
                elif w_svg < w_bg:
                    x_svg = width / 2 - w_svg / 2 + (w_svg / 2 + x_shift)
                    # When SVG is smaller, PDF spans full width, so center is at w_bg/2
                    highlights_x_translation = w_bg / 2
                if h_svg > h_bg:
                    y_bg = -y_shift
                elif h_svg < h_bg:
                    y_svg = y_shift

                # create the merged page in independent document as show_pdf_page can't be done on the same document
                doc = fitz.open()
                page = doc.new_page(-1, width=width, height=height)
                page.show_pdf_page(
                    fitz.Rect(x_bg, y_bg, x_bg + w_bg, y_bg + h_bg),
                    rmc_pdf_src,
                    page_idx,
                    rotate=-page_rotation,
                )
                page.show_pdf_page(
                    fitz.Rect(x_svg, y_svg, x_svg + w_svg, y_svg + h_svg), svg_pdf, 0
                )

                rmc_pdf_src.insert_pdf(doc, start_at=page_idx)
            else:
                rmc_pdf_src.insert_pdf(svg_pdf, start_at=page_idx)
            rmc_pdf_src.delete_page(page_idx + 1)
        except AttributeError:
            add_error_annotation(page)
        finally:
            temp_pdf.close()
            os.remove(temp_pdf.name)

        if ann_data:
            if ann_data["highlights"]:
                for highlight in ann_data["highlights"]:
                    apply_smart_highlight(
                        rmc_pdf_src[page_idx], highlight, highlights_x_translation
                    )

    output_pdf_path = output_dir / f"{relative_doc_path} _remarks.pdf"
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    rmc_pdf_src.ez_save(output_pdf_path, garbage=4)

    output_obsidian_path = output_dir / f"{relative_doc_path}"
    obsidian_markdown.save(output_obsidian_path)

    sidecar_path = output_dir/f"{relative_doc_path} _scrybble.json"
    sidecar_path.write_text(json.dumps({"annotation_pages": len(document.rm_annotation_files)}))
