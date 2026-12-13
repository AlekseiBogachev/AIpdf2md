"""Deterministic conversion pipeline orchestration for AIpdf2md.

The page loop, quality triage chain (docling -> docling+OCR -> VLM),
result assembly and saving all run in code. The LLM is used only as a
quality judge (structured output) and as the VLM transcription fallback.
Progress is shown with tqdm bars and expert status narration.
"""

import json
import logging
from enum import StrEnum
from pathlib import Path

from langchain_openrouter import ChatOpenRouter
from omegaconf import DictConfig
from pydantic import BaseModel, Field
from tqdm import tqdm

from aipdf2md.config import load_config, load_env
from aipdf2md.log import log_page_stat, setup_logging
from aipdf2md.prompts import JUDGE_PROMPT
from aipdf2md.tools import (
    inspect_pdf,
    make_output_path,
    parse_page_docling,
    save_markdown,
    vlm_transcribe_page,
)

logger = logging.getLogger(__name__)


class Method(StrEnum):
    """Canonical page recognition methods used across the pipeline.

    Members are plain strings (``StrEnum``), so they serialize directly
    into CSV rows, f-strings and log messages.
    """

    PARSING = "parsing"  # docling, embedded text layer
    OCR = "ocr"  # docling with OCR
    VLM = "vlm"  # VLM transcription
    FAILED = "failed"  # no method produced an acceptable result


_METHOD_DISPLAY: dict[Method, str] = {
    Method.PARSING: "docling",
    Method.OCR: "docling+OCR",
    Method.VLM: "VLM",
    Method.FAILED: "VLM (failed)",
}


class QualityAssessment(BaseModel):
    """Quality assessment of a single-page conversion result."""

    acceptable: bool = Field(
        description="Whether the conversion result is acceptable."
    )
    reason: str = Field(description="Brief justification of the verdict.")


def _narrate(message: str) -> None:
    """Emit a user-facing status line and mirror it into the log.

    Parameters
    ----------
    message : str
        The status line to show above the progress bar and to log.
    """
    tqdm.write(message)
    logger.info(message)


def _warn(message: str) -> None:
    """Emit a user-facing warning and mirror it into the log.

    Parameters
    ----------
    message : str
        The warning to show above the progress bar and to log.
    """
    tqdm.write(f"WARNING: {message}")
    logger.warning(message)


def judge_quality(
    text: str,
    page: int,
    config: DictConfig | None = None,
) -> QualityAssessment:
    """Assess the quality of a converted page with an LLM judge.

    The judge is a single structured-output call. Texts longer than
    ``judge.max_chars`` from the configuration are truncated symmetrically
    (head + tail); ``max_chars: 0`` disables truncation. Judge failures
    are treated as "unacceptable" so the triage chain escalates.

    Parameters
    ----------
    text : str
        The conversion result to assess.
    page : int
        1-based page number the text belongs to.
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    QualityAssessment
        The verdict with a brief justification.
    """
    cfg = config if config is not None else load_config()
    max_chars = int(cfg.judge.max_chars)
    excerpt = text
    if 0 < max_chars < len(excerpt):
        half = max_chars // 2
        excerpt = excerpt[:half] + "\n...\n" + excerpt[-half:]
    prompt = f"{JUDGE_PROMPT}\n\nPage number: {page}\n---\n{excerpt}\n---"
    logger.debug("judge prompt for page %d:\n%s", page, prompt)
    judge = ChatOpenRouter(
        model=cfg.agent.model,
        temperature=cfg.agent.temperature,
        base_url=cfg.base_url,
    ).with_structured_output(QualityAssessment)
    try:
        verdict = judge.invoke(prompt)
    except Exception as exc:  # noqa: BLE001 - escalate on any judge failure
        logger.exception("judge call failed for page %d", page)
        return QualityAssessment(
            acceptable=False, reason=f"judge call failed: {exc}"
        )
    logger.info(
        "judge verdict for page %d: acceptable=%s (%s)",
        page,
        verdict.acceptable,
        verdict.reason,
    )
    return verdict


def convert_page(
    pdf_path: str | Path,
    page: int,
    position: int,
    total: int,
    config: DictConfig | None = None,
) -> tuple[str, Method]:
    """Convert one PDF page to Markdown via the deterministic triage chain.

    Tries docling, then docling with OCR, then the VLM, keeping the first
    result the LLM judge accepts. Every step is narrated to the user.
    A page no method recognized is returned with ``Method.FAILED``.

    Parameters
    ----------
    pdf_path : str | Path
        Path to the PDF file.
    page : int
        1-based page number in the document.
    position : int
        1-based position of the page within the converted range.
    total : int
        Number of pages in the converted range (for progress narration).
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    tuple[str, Method]
        The Markdown text (or an ``ERROR:`` placeholder) and the canonical
        recognition method.
    """
    cfg = config if config is not None else load_config()
    path = str(pdf_path)

    _narrate(
        f"Page {page} ({position} of {total}) — extracting the embedded "
        "text layer with docling..."
    )
    text = parse_page_docling.invoke(
        {"pdf_path": path, "page": page, "use_ocr": False}
    )
    verdict = judge_quality(text, page, cfg)
    if verdict.acceptable:
        _narrate(
            f"Page {page} — docling output accepted ({len(text):,} characters)"
        )
        return text, Method.PARSING
    _narrate(
        f"Page {page} — text layer rejected ({verdict.reason}); "
        f"escalating to OCR at {cfg.ocr.dpi} DPI"
    )

    text = parse_page_docling.invoke(
        {"pdf_path": path, "page": page, "use_ocr": True}
    )
    verdict = judge_quality(text, page, cfg)
    if verdict.acceptable:
        _narrate(
            f"Page {page} — OCR output accepted ({len(text):,} characters)"
        )
        return text, Method.OCR
    _narrate(
        f"Page {page} — OCR output failed the quality check "
        f"({verdict.reason}); falling back to VLM transcription"
    )

    text = vlm_transcribe_page.invoke({"pdf_path": path, "page": page})
    if text.startswith("ERROR:"):
        _narrate(f"Page {page} — VLM transcription failed: {text}")
        return text, Method.FAILED
    _narrate(
        f"Page {page} — VLM transcription completed ({len(text):,} characters)"
    )
    return text, Method.VLM


def convert_document(
    pdf_path: str | Path,
    start: int | None = None,
    end: int | None = None,
    output_path: str | Path | None = None,
    config: DictConfig | None = None,
) -> str:
    """Convert a PDF document (or a page range of it) to Markdown.

    Pages are processed one by one; each page is appended to the output
    file immediately, so an unexpected shutdown never loses finished work.

    Parameters
    ----------
    pdf_path : str | Path
        Path to the PDF file.
    start : int | None, optional
        1-based first page to convert. Defaults to the first page.
    end : int | None, optional
        1-based last page to convert. Defaults to the last page.
    output_path : str | Path | None, optional
        Explicit output file path. When omitted, the path is derived from
        ``processed_data_dir`` via ``make_output_path``.
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    str
        A report with the output path and the method used per page.
    """
    cfg = config if config is not None else load_config()
    info = json.loads(inspect_pdf.invoke({"pdf_path": str(pdf_path)}))
    if not info["exists"]:
        return f"Error: file not found: {pdf_path}"
    if info.get("error"):
        return f"Error: cannot read {pdf_path}: {info['error']}"
    page_count = info["page_count"]
    if page_count == 0:
        return f"Error: the PDF file contains 0 pages: {pdf_path}"

    first = start if start is not None else 1
    last = end if end is not None else page_count
    if not (1 <= first <= last <= page_count):
        return (
            f"Error: invalid page range {first}-{last} for a "
            f"{page_count}-page document: {pdf_path}"
        )
    whole = first == 1 and last == page_count
    if output_path is not None:
        out_path = str(output_path)
    else:
        out_path = make_output_path.invoke(
            {
                "pdf_path": str(pdf_path),
                "start": None if whole else first,
                "end": None if whole else last,
            }
        )
    logger.info(
        "converting %s pages %d-%d -> %s", pdf_path, first, last, out_path
    )

    methods: dict[int, Method] = {}
    pages = tqdm(
        range(first, last + 1),
        desc=f"Pages of {Path(pdf_path).name}",
        unit="page",
        leave=False,
    )
    for page in pages:
        text, method = convert_page(
            pdf_path,
            page,
            page - first + 1,
            last - first + 1,
            cfg,
        )
        log_page_stat(
            cfg.logging.dir,
            Path(pdf_path).name,
            cfg.agent.model,
            cfg.vlm.model,
            page,
            method,
        )
        if method is Method.FAILED:
            text = f"*{text}*"
        methods[page] = method
        save_markdown.invoke(
            {
                "text": f"## Page {page}\n\n{text}",
                "output_path": out_path,
                "append": page != first,
            }
        )

    lines = [
        f"The PDF file `{pdf_path}` (pages {first}-{last} of "
        f"{page_count}) has been converted to Markdown.",
        "",
        f"**Output path:** `{out_path}`",
        "",
        "**Conversion method per page:**",
    ]
    lines += [
        f"- Page {page}: {_METHOD_DISPLAY[method]}"
        for page, method in methods.items()
    ]
    failed = [p for p, m in methods.items() if m is Method.FAILED]
    if failed:
        failed_pages = ", ".join(str(p) for p in failed)
        lines += ["", f"**Failed pages:** {failed_pages}"]
    report = "\n".join(lines)
    logger.info("conversion finished:\n%s", report)
    return report


def convert_queue(config: DictConfig | None = None) -> str:
    """Convert all PDF files from the configured raw data directory.

    Files are filtered by the ``.pdf`` extension; a file that fails
    inspection produces a warning and is skipped. An outer tqdm bar shows
    queue progress while each file displays its own pages bar.

    Parameters
    ----------
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    str
        A summary with the outcome for every queued file.
    """
    cfg = config if config is not None else load_config()
    raw_dir = Path(str(cfg.raw_data_dir))
    if not raw_dir.is_dir():
        return f"Error: raw data directory not found: {raw_dir}"
    pdfs = sorted(raw_dir.glob("*.pdf"))
    if not pdfs:
        return f"No PDF files found in {raw_dir}."

    outcomes: list[str] = []
    for pdf in tqdm(pdfs, desc="Converting files", unit="file"):
        _narrate(f"Processing {pdf.name}...")
        info = json.loads(inspect_pdf.invoke({"pdf_path": str(pdf)}))
        reason = (
            None
            if info["exists"] and info["page_count"] > 0
            else info.get("error") or "file missing or 0 pages"
        )
        if reason is not None:
            _warn(f"skipping {pdf.name}: {reason}")
            outcomes.append(f"- `{pdf.name}` — skipped ({reason})")
            continue
        convert_document(pdf, config=cfg)
        outcomes.append(f"- `{pdf.name}` — converted")

    summary = "\n".join(["Batch conversion finished:", *outcomes])
    logger.info("batch finished:\n%s", summary)
    return summary


def run(
    input_file: str | Path | None = None,
    output_file: str | Path | None = None,
    start: int | None = None,
    end: int | None = None,
    config_path: str | Path | None = None,
) -> str:
    """Convert PDF file(s) into Markdown.

    Loads environment variables from ``.env`` (overriding existing ones),
    loads the configuration and sets up logging. Without ``input_file``
    the whole raw data directory is converted in batch mode; with
    ``input_file`` only that file is converted.

    Parameters
    ----------
    input_file : str | Path | None, optional
        Single PDF to convert. None selects batch mode.
    output_file : str | Path | None, optional
        Output Markdown path for single-file mode. When omitted, the path
        is derived from ``processed_data_dir``.
    start : int | None, optional
        1-based first page (single-file mode). Defaults to the first page.
    end : int | None, optional
        1-based last page (single-file mode). Defaults to the last page.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.

    Returns
    -------
    str
        The conversion report (single file) or batch summary.
    """
    load_env()
    cfg = load_config(config_path)
    setup_logging(cfg.logging.level, cfg.logging.dir)
    if input_file is None:
        return convert_queue(cfg)
    return convert_document(input_file, start, end, output_file, cfg)
