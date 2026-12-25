"""Tools for the AIpdf2md conversion workflow.

Each ``@tool`` function is invoked by the pipeline nodes. Heavy
third-party imports (docling, pypdfium2) are deferred to first use.
"""

import base64
import io
import json
import logging
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from omegaconf import DictConfig
from tqdm import tqdm

from aipdf2md.config import load_config
from aipdf2md.pdf_parser.prompts import VLM_PROMPT

logger = logging.getLogger(__name__)

_CONFIG: DictConfig | None = None
_CONVERTERS: dict[bool, object] = {}


def _cfg() -> DictConfig:
    """Return the cached configuration, loading it on first call.

    Returns
    -------
    DictConfig
        The configuration.
    """
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def set_config(config: DictConfig) -> None:
    """Inject the configuration for all tools in this module.

    Parameters
    ----------
    config : DictConfig
        The configuration to use instead of loading ``config.yaml``.
    """
    global _CONFIG
    _CONFIG = config


def _get_converter(use_ocr: bool):
    """Return a cached docling DocumentConverter for the given OCR mode.

    Parameters
    ----------
    use_ocr : bool
        Whether the converter should apply OCR.

    Returns
    -------
    docling.document_converter.DocumentConverter
        The configured converter.
    """
    if use_ocr not in _CONVERTERS:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import (
            DocumentConverter,
            PdfFormatOption,
        )

        options = PdfPipelineOptions(do_ocr=use_ocr)
        if use_ocr:
            options.images_scale = _cfg().pdf_parser.ocr.dpi / 72
        _CONVERTERS[use_ocr] = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=options)
            }
        )
    return _CONVERTERS[use_ocr]


@tool
def inspect_pdf(pdf_path: str) -> str:
    """Check a PDF file and report whether it exists and how many pages it has.

    Parameters
    ----------
    pdf_path : str
        Path to the PDF file.

    Returns
    -------
    str
        JSON string with keys ``exists``, ``page_count`` and optionally
        ``error``.
    """
    logger.info("inspect_pdf called: pdf_path=%s", pdf_path)
    path = Path(pdf_path)
    if not path.is_file():
        logger.warning("inspect_pdf: file not found: %s", pdf_path)
        return json.dumps({"exists": False, "page_count": 0})
    import pypdfium2 as pdfium

    try:
        with pdfium.PdfDocument(str(path)) as pdf:
            page_count = len(pdf)
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as-is
        logger.exception("inspect_pdf: failed to read %s", pdf_path)
        return json.dumps({"exists": True, "page_count": 0, "error": str(exc)})
    logger.info("inspect_pdf: %s has %d pages", pdf_path, page_count)
    return json.dumps({"exists": True, "page_count": page_count})


@tool
def parse_page_docling(pdf_path: str, page: int, use_ocr: bool) -> str:
    """Parse a single PDF page with docling and return it as Markdown text.

    Parameters
    ----------
    pdf_path : str
        Path to the PDF file.
    page : int
        1-based page number.
    use_ocr : bool
        Whether to apply OCR during parsing.

    Returns
    -------
    str
        The page content in Markdown, or an error message starting with
        ``ERROR:``.
    """
    logger.info(
        "parse_page_docling called: pdf_path=%s page=%d use_ocr=%s",
        pdf_path,
        page,
        use_ocr,
    )
    converter = _get_converter(use_ocr)
    try:
        result = converter.convert(str(pdf_path), page_range=(page, page))
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as-is
        logger.exception("parse_page_docling failed on page %d", page)
        return f"ERROR: docling failed on page {page}: {exc}"
    text = result.document.export_to_markdown()
    logger.info(
        "parse_page_docling: page %d -> %d characters (use_ocr=%s)",
        page,
        len(text),
        use_ocr,
    )
    logger.debug("parse_page_docling page %d output:\n%s", page, text)
    return text


@tool
def vlm_transcribe_page(pdf_path: str, page: int) -> str:
    """Rasterize a PDF page and transcribe it into Markdown with a VLM.

    The page image is sent to the vision-language model configured in
    ``config.yaml`` via an OpenAI-compatible provider. An empty response
    is retried up to ``pdf_parser.vlm.retries`` attempts in total and
    then reported as an ``ERROR:`` message. If the response is cut off at
    the output token limit (``finish_reason=length``), the truncated
    Markdown is still returned, but a warning is printed to the console
    and written to the log.

    Parameters
    ----------
    pdf_path : str
        Path to the PDF file.
    page : int
        1-based page number.

    Returns
    -------
    str
        The transcribed Markdown, or an error message starting with
        ``ERROR:``.
    """
    logger.info(
        "vlm_transcribe_page called: pdf_path=%s page=%d", pdf_path, page
    )
    import pypdfium2 as pdfium

    cfg = _cfg()
    try:
        with pdfium.PdfDocument(str(pdf_path)) as pdf:
            bitmap = pdf[page - 1].render(scale=cfg.pdf_parser.vlm.dpi / 72)
            image = bitmap.to_pil()
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as-is
        logger.exception("vlm_transcribe_page: render failed on page %d", page)
        return f"ERROR: failed to render page {page}: {exc}"

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data_url = (
        "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    )

    from langchain_openai import ChatOpenAI

    vlm = ChatOpenAI(
        model=cfg.pdf_parser.vlm.model,
        temperature=cfg.pdf_parser.vlm.temperature,
        max_tokens=cfg.pdf_parser.vlm.max_tokens,
        base_url=cfg.provider.base_url,
    )
    message = HumanMessage(
        content=[
            {"type": "text", "text": VLM_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    )
    logger.info(
        "vlm_transcribe_page: sending page %d to VLM model=%s dpi=%s",
        page,
        cfg.pdf_parser.vlm.model,
        cfg.pdf_parser.vlm.dpi,
    )
    for attempt in range(1, cfg.pdf_parser.vlm.retries + 1):
        try:
            response = vlm.invoke([message])
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller
            logger.exception(
                "vlm_transcribe_page: VLM request failed page %d", page
            )
            return f"ERROR: VLM request failed for page {page}: {exc}"
        content = response.content
        if isinstance(content, list):
            content = "".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
            )
        text = str(content).strip()
        finish_reason = response.response_metadata.get("finish_reason", "?")
        logger.info(
            "vlm_transcribe_page: page %d attempt %d -> %d characters "
            "(finish_reason=%s)",
            page,
            attempt,
            len(text),
            finish_reason,
        )
        if text:
            if finish_reason == "length":
                msg = (
                    f"vlm_transcribe_page: page {page} of {pdf_path} was "
                    "truncated at the output token limit "
                    "(finish_reason=length); the Markdown is incomplete. "
                    "Raise vlm.max_tokens or switch vlm.model to a model "
                    "with a larger output limit."
                )
                tqdm.write(f"WARNING: {msg}")
                logger.warning(msg)
            logger.debug("vlm_transcribe_page page %d output:\n%s", page, text)
            return text
        logger.warning(
            "vlm_transcribe_page: empty response for page %d "
            "(attempt %d, finish_reason=%s)",
            page,
            attempt,
            finish_reason,
        )
    return (
        f"ERROR: VLM returned an empty response for page {page} "
        f"after {cfg.pdf_parser.vlm.retries} attempts"
    )


@tool
def make_output_path(
    pdf_path: str,
    start: int | None = None,
    end: int | None = None,
) -> str:
    """Build the default Markdown output path for a PDF file.

    Parameters
    ----------
    pdf_path : str
        Path to the source PDF file.
    start : int | None, optional
        1-based first page of the converted range, if not the whole document.
    end : int | None, optional
        1-based last page of the converted range, if not the whole document.

    Returns
    -------
    str
        Path under the configured ``pdf_parser.output_dir``:
        ``<stem>.md`` for a whole document, ``<stem>_page_<N>.md`` for a
        single page and ``<stem>_pages_<S>-<E>.md`` for a page range.
    """
    stem = Path(pdf_path).stem
    if start is None and end is None:
        name = f"{stem}.md"
    elif start == end:
        name = f"{stem}_page_{start}.md"
    else:
        name = f"{stem}_pages_{start}-{end}.md"
    output = Path(str(_cfg().pdf_parser.output_dir)) / name
    logger.info("make_output_path: %s -> %s", pdf_path, output)
    return str(output)


@tool
def make_pages_dir(pdf_path: str) -> str:
    """Build the default per-page output directory for a PDF file.

    Parameters
    ----------
    pdf_path : str
        Path to the source PDF file.

    Returns
    -------
    str
        Directory path under the configured ``pdf_parser.output_dir``:
        ``<stem>`` (the catalog id). Used in split-pages mode, where each
        converted page is written to its own Markdown file.
    """
    output = Path(str(_cfg().pdf_parser.output_dir)) / Path(pdf_path).stem
    logger.info("make_pages_dir: %s -> %s", pdf_path, output)
    return str(output)


@tool
def make_page_path(output_dir: str, page: int, page_count: int) -> str:
    """Build the Markdown file path for a single page in split-pages mode.

    The page number is zero-padded to the width of the document's page
    count, so the per-page files sort naturally (``page_007.md`` for a
    150-page document).

    Parameters
    ----------
    output_dir : str
        Directory holding the per-page Markdown files.
    page : int
        Absolute 1-based page number.
    page_count : int
        Total page count of the source document; sets the padding width.

    Returns
    -------
    str
        ``<output_dir>/page_<NNN>.md``.
    """
    path = Path(output_dir) / f"page_{page:0{len(str(page_count))}d}.md"
    logger.info("make_page_path: page %d -> %s", page, path)
    return str(path)


@tool
def save_markdown(text: str, output_path: str, append: bool = False) -> str:
    """Save Markdown text to a file.

    Parameters
    ----------
    text : str
        Markdown content to write.
    output_path : str
        Destination file path.
    append : bool, optional
        Append to the file instead of overwriting it.

    Returns
    -------
    str
        Confirmation message with the written path.
    """
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as fh:
        fh.write(text)
        if not text.endswith("\n"):
            fh.write("\n")
    logger.info(
        "save_markdown: wrote %d characters to %s (mode=%s)",
        len(text),
        path,
        mode,
    )
    return f"Saved {len(text)} characters to {path}"


ALL_TOOLS = [
    inspect_pdf,
    parse_page_docling,
    vlm_transcribe_page,
    make_output_path,
    make_pages_dir,
    make_page_path,
    save_markdown,
]
