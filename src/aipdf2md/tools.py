"""Tools for the AIpdf2md agent.

Each function is exposed to the agent as a LangChain ``@tool``. Heavy
third-party imports (docling, pypdfium2) are deferred to first use.
"""

import base64
import io
import json
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from omegaconf import DictConfig

from aipdf2md.config import load_config
from aipdf2md.prompts import VLM_PROMPT

_CONFIG: DictConfig | None = None
_CONVERTERS: dict[bool, object] = {}


def _cfg() -> DictConfig:
    """Return the cached agent configuration, loading it on first call.

    Returns
    -------
    DictConfig
        The agent configuration.
    """
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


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
            options.images_scale = _cfg().ocr.dpi / 72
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
    path = Path(pdf_path)
    if not path.is_file():
        return json.dumps({"exists": False, "page_count": 0})
    import pypdfium2 as pdfium

    try:
        with pdfium.PdfDocument(str(path)) as pdf:
            page_count = len(pdf)
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent as-is
        return json.dumps({"exists": True, "page_count": 0, "error": str(exc)})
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
    converter = _get_converter(use_ocr)
    try:
        result = converter.convert(str(pdf_path), page_range=(page, page))
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent as-is
        return f"ERROR: docling failed on page {page}: {exc}"
    return result.document.export_to_markdown()


@tool
def vlm_transcribe_page(pdf_path: str, page: int) -> str:
    """Rasterize a PDF page and transcribe it into Markdown with a VLM.

    The page image is sent to the vision-language model configured in
    ``config.yaml`` via OpenRouter.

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
    import pypdfium2 as pdfium

    cfg = _cfg()
    try:
        with pdfium.PdfDocument(str(pdf_path)) as pdf:
            bitmap = pdf[page - 1].render(scale=cfg.vlm.dpi / 72)
            image = bitmap.to_pil()
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent as-is
        return f"ERROR: failed to render page {page}: {exc}"

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data_url = (
        "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    )

    from langchain_openrouter import ChatOpenRouter

    vlm = ChatOpenRouter(
        model=cfg.vlm.model,
        temperature=cfg.vlm.temperature,
        max_tokens=cfg.vlm.max_tokens,
        base_url=cfg.base_url,
    )
    message = HumanMessage(
        content=[
            {"type": "text", "text": VLM_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    )
    try:
        response = vlm.invoke([message])
    except Exception as exc:  # noqa: BLE001 - surfaced to the agent as-is
        return f"ERROR: VLM request failed for page {page}: {exc}"
    return str(response.content).strip()


@tool
def make_output_path(pdf_path: str, page: int | None = None) -> str:
    """Build the default Markdown output path for a PDF file.

    Parameters
    ----------
    pdf_path : str
        Path to the source PDF file.
    page : int | None, optional
        1-based page number when converting a single page, otherwise None.

    Returns
    -------
    str
        Path under ``data/processed/`` relative to the project root:
        ``<stem>.md`` for a whole document, ``<stem>_page_<N>.md`` for a
        single page.
    """
    stem = Path(pdf_path).stem
    name = f"{stem}.md" if page is None else f"{stem}_page_{page}.md"
    return str(Path("data") / "processed" / name)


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
    return f"Saved {len(text)} characters to {path}"


ALL_TOOLS = [
    inspect_pdf,
    parse_page_docling,
    vlm_transcribe_page,
    make_output_path,
    save_markdown,
]
