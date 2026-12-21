"""Conversion pipeline orchestration for AIpdf2md, built on LangGraph.

The file queue, the page loop and the quality triage chain
(docling -> docling+OCR -> VLM) are modeled as a ``StateGraph`` whose
state is checkpointed between nodes with ``SqliteSaver``. A crashed run
is resumed from the last checkpoint by re-invoking the graph with the
same thread id (the ``--resume`` CLI flag). The LLM is used only as a
quality judge (structured output) and as the VLM transcription fallback.
"""

import hashlib
import json
import logging
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from omegaconf import DictConfig
from pydantic import BaseModel, Field
from tqdm import tqdm

from aipdf2md.config import load_config, load_env
from aipdf2md.log import log_page_stat, setup_logging
from aipdf2md.pdf_parser.prompts import JUDGE_PROMPT
from aipdf2md.pdf_parser.tools import (
    inspect_pdf,
    make_output_path,
    make_page_path,
    make_pages_dir,
    parse_page_docling,
    save_markdown,
    set_config,
    vlm_transcribe_page,
)

logger = logging.getLogger(__name__)


class Method(StrEnum):
    """Canonical page recognition methods used across the pipeline.

    Members are plain strings (``StrEnum``), so they serialize directly
    into checkpoints, CSV rows, f-strings and log messages.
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


class PipelineState(TypedDict):
    """Serializable state of the conversion pipeline.

    Attributes
    ----------
    files : list[str]
        Queue of PDF paths to convert.
    file_idx : int
        Index of the file currently being processed.
    page_count, first, last : int
        Page count of the current file and the converted page range.
    out_path : str
        Output Markdown path of the current file.
    page : int
        Current 1-based page number.
    text : str
        Latest candidate Markdown of the current page.
    method : str
        Canonical ``Method`` value of the current triage stage.
    verdict : bool
        Last judge verdict for the current page.
    methods : dict[int, str]
        Accumulated page -> method mapping for the report.
    outcomes : list[str]
        Per-file summary lines (batch mode).
    input_file, output_file : str | None
        Single-file mode parameters; ``input_file=None`` selects batch.
    start, end : int | None
        Requested page range (None = document bounds).
    split_pages : bool
        Whether each converted page is written to its own Markdown file
        (``--split-pages``); ``out_path`` is then the pages directory.
    skip : bool
        Whether the current file is being skipped.
    fresh : bool
        Whether the current output file may be overwritten (reset per
        file; survives checkpoints so resumed runs never wipe progress).
    error : str
        Fatal error message, if any.
    report : str
        Final report assembled by the ``finalize`` node.
    """

    files: list[str]
    file_idx: int
    page_count: int
    first: int
    last: int
    out_path: str
    page: int
    text: str
    method: str
    verdict: bool
    methods: dict[int, str]
    outcomes: list[str]
    input_file: str | None
    output_file: str | None
    start: int | None
    end: int | None
    split_pages: bool
    skip: bool
    fresh: bool
    error: str
    report: str


class QualityAssessment(BaseModel):
    """Quality assessment of a single-page conversion result."""

    acceptable: bool = Field(
        description="Whether the conversion result is acceptable."
    )
    reason: str = Field(description="Brief justification of the verdict.")


_CFG: DictConfig | None = None
_QUEUE_BAR: tqdm | None = None
_PAGE_BAR: tqdm | None = None


def _cfg() -> DictConfig:
    """Return the cached configuration, loading it on first call.

    Returns
    -------
    DictConfig
        The configuration.
    """
    global _CFG
    if _CFG is None:
        _CFG = load_config()
    return _CFG


def _set_cfg(cfg: DictConfig) -> None:
    """Inject the configuration for the pipeline and the tools module.

    Parameters
    ----------
    cfg : DictConfig
        The configuration to share with all nodes and tools.
    """
    global _CFG
    _CFG = cfg
    set_config(cfg)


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


def _sync_bars(state: PipelineState) -> None:
    """Create or update the tqdm bars from the pipeline state.

    Bars are transient display objects: they are not part of the
    checkpointed state and are simply rebuilt from it, so a resumed run
    shows the correct position again.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.
    """
    global _QUEUE_BAR, _PAGE_BAR
    total_files = len(state["files"])
    queue_done = state["file_idx"] >= total_files
    if total_files > 1:
        if _QUEUE_BAR is None or _QUEUE_BAR.total != total_files:
            _QUEUE_BAR = tqdm(
                total=total_files, desc="Converting files", unit="file"
            )
        _QUEUE_BAR.n = min(state["file_idx"], total_files)
        _QUEUE_BAR.refresh()
    total_pages = state["last"] - state["first"] + 1
    if state["out_path"] and total_pages > 0 and not queue_done:
        desc = f"Pages of {Path(state['files'][state['file_idx']]).name}"
        if (
            _PAGE_BAR is None
            or _PAGE_BAR.total != total_pages
            or _PAGE_BAR.desc != desc
        ):
            if _PAGE_BAR is not None:
                _PAGE_BAR.close()
            _PAGE_BAR = tqdm(
                total=total_pages, desc=desc, unit="page", leave=False
            )
        _PAGE_BAR.n = max(state["page"] - state["first"], 0)
        _PAGE_BAR.refresh()


def _close_bars() -> None:
    """Close any open tqdm bars."""
    global _QUEUE_BAR, _PAGE_BAR
    for bar in (_PAGE_BAR, _QUEUE_BAR):
        if bar is not None:
            bar.close()
    _QUEUE_BAR = _PAGE_BAR = None


def truncate_excerpt(text: str, max_chars: int) -> str:
    """Truncate a page text symmetrically for an LLM prompt.

    Texts longer than ``max_chars`` are cut in the middle; the cut is
    marked explicitly so the judge does not treat it as missing content.
    ``max_chars <= 0`` disables truncation.

    Parameters
    ----------
    text : str
        The page text to shorten.
    max_chars : int
        Maximum excerpt length; 0 or negative disables truncation.

    Returns
    -------
    str
        The (possibly shortened) excerpt.
    """
    if 0 < max_chars < len(text):
        half = max_chars // 2
        return (
            text[:half]
            + "\n<<< MIDDLE OF THE PAGE OMITTED FOR LENGTH >>>\n"
            + text[-half:]
        )
    return text


def judge_quality(
    text: str,
    page: int,
    config: DictConfig | None = None,
) -> QualityAssessment:
    """Assess the quality of a converted page with an LLM judge.

    The judge is a single structured-output call. Texts longer than
    ``judge.max_chars`` from the configuration are truncated symmetrically
    (head + tail); ``max_chars: 0`` disables truncation. The call is
    capped at ``judge.max_tokens`` output tokens and fails fast
    (``judge.timeout``, ``judge.max_retries``), so a runaway or stalled
    generation escalates within seconds-to-minutes instead of streaming
    up to the model's output ceiling. Judge failures are treated as
    "unacceptable" so the triage chain escalates.

    Parameters
    ----------
    text : str
        The conversion result to assess.
    page : int
        1-based page number the text belongs to.
    config : DictConfig | None, optional
        The configuration. When omitted, the cached/injected one is
        used, falling back to ``config.yaml``.

    Returns
    -------
    QualityAssessment
        The verdict with a brief justification.
    """
    cfg = config if config is not None else _cfg()
    excerpt = truncate_excerpt(text, int(cfg.pdf_parser.judge.max_chars))
    prompt = f"{JUDGE_PROMPT}\n\nPage number: {page}\n---\n{excerpt}\n---"
    logger.debug("judge prompt for page %d:\n%s", page, prompt)
    judge = ChatOpenAI(
        model=cfg.pdf_parser.judge.model,
        temperature=cfg.pdf_parser.judge.temperature,
        base_url=cfg.provider.base_url,
        max_tokens=cfg.pdf_parser.judge.max_tokens,
        timeout=cfg.pdf_parser.judge.timeout,
        max_retries=cfg.pdf_parser.judge.max_retries,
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


# --------------------------------------------------------------------------
# Graph nodes
# --------------------------------------------------------------------------


def _resolve_page_bounds(
    start: int | None,
    end: int | None,
    page_count: int,
) -> tuple[int, int, str]:
    """Resolve the effective 1-based page range for a document.

    Parameters
    ----------
    start, end : int | None
        Requested range bounds; None selects the document bound.
    page_count : int
        Total pages of the document.

    Returns
    -------
    tuple[int, int, str]
        The effective ``(first, last, reason)``; ``reason`` is an error
        message when the requested range is invalid, else "".
    """
    first = start if start is not None else 1
    last = end if end is not None else page_count
    if not (1 <= first <= last <= page_count):
        return (
            first,
            last,
            f"invalid page range {first}-{last} for a "
            f"{page_count}-page document",
        )
    return first, last, ""


def _resolve_output_path(
    pdf_path: str,
    output_file: str | None,
    split_pages: bool,
    first: int,
    last: int,
    page_count: int,
) -> str:
    """Build the output path for the current file.

    Parameters
    ----------
    pdf_path : str
        Path of the source PDF (used for default naming).
    output_file : str | None
        Explicit output path of single-file mode; wins over defaults.
    split_pages : bool
        Per-page output mode; the path is then a pages directory.
    first, last, page_count : int
        Effective page range and the document length (whole-document
        conversions get the plain default name).

    Returns
    -------
    str
        The output file or pages directory path.
    """
    if output_file is not None:
        return output_file
    if split_pages:
        return make_pages_dir.invoke({"pdf_path": pdf_path})
    whole = first == 1 and last == page_count
    return make_output_path.invoke(
        {
            "pdf_path": pdf_path,
            "start": None if whole else first,
            "end": None if whole else last,
        }
    )


def _node_init_queue(state: PipelineState) -> dict:
    """Build the file queue from the mode parameters.

    Parameters
    ----------
    state : PipelineState
        The initial state.

    Returns
    -------
    dict
        Updated ``files``, ``file_idx`` and possibly ``error``.
    """
    cfg = _cfg()
    if state["input_file"] is not None:
        files = [state["input_file"]]
    else:
        raw_dir = Path(str(cfg.pdf_parser.input_dir))
        if not raw_dir.is_dir():
            return {
                "files": [],
                "error": f"raw data directory not found: {raw_dir}",
            }
        files = sorted(str(p) for p in raw_dir.glob("*.pdf"))
        if not files:
            return {
                "files": [],
                "error": f"No PDF files found in {raw_dir}.",
            }
    logger.info("queue initialized with %d file(s)", len(files))
    return {"files": files, "file_idx": 0}


def _node_load_file(state: PipelineState) -> dict:
    """Inspect the current file and prepare its conversion fields.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        Updated document fields, or ``skip``/``outcomes`` on failure.
    """
    pdf = state["files"][state["file_idx"]]
    name = Path(pdf).name
    _narrate(f"Processing {name}...")
    info = json.loads(inspect_pdf.invoke({"pdf_path": pdf}))
    reason = None
    if not info["exists"]:
        reason = "file not found"
    elif info.get("error"):
        reason = str(info["error"])
    elif info["page_count"] == 0:
        reason = "the PDF file contains 0 pages"

    first, last, bounds_reason = _resolve_page_bounds(
        state["start"], state["end"], info["page_count"]
    )
    if reason is None and bounds_reason:
        reason = bounds_reason

    out_path = ""
    if reason is None:
        out_path = _resolve_output_path(
            pdf,
            state["output_file"],
            state["split_pages"],
            first,
            last,
            info["page_count"],
        )
        if state["split_pages"] and Path(out_path).is_file():
            reason = f"output path is an existing file: {out_path}"
    if reason is not None:
        _warn(f"skipping {name}: {reason}")
        return {
            "skip": True,
            "outcomes": [
                *state["outcomes"],
                f"- `{name}` — skipped ({reason})",
            ],
            "error": reason if state["input_file"] is not None else "",
        }

    # Split mode never deletes anything: pages of the converted range are
    # overwritten, page files outside the range are left untouched.
    if not state["split_pages"] and state["fresh"] and Path(out_path).exists():
        logger.info("fresh run: removing existing output %s", out_path)
        Path(out_path).unlink()
    logger.info("converting %s pages %d-%d -> %s", pdf, first, last, out_path)
    update = {
        "skip": False,
        "fresh": False,
        "page_count": info["page_count"],
        "first": first,
        "last": last,
        "out_path": out_path,
        "page": first,
        "methods": {},
        "error": "",
    }
    _sync_bars({**state, **update})
    return update


def _node_parse(state: PipelineState) -> dict:
    """Parse the current page with docling (no OCR).

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        The page text and ``Method.PARSING``.
    """
    pdf = state["files"][state["file_idx"]]
    page = state["page"]
    position = page - state["first"] + 1
    total = state["last"] - state["first"] + 1
    _narrate(
        f"Page {page} ({position} of {total}) — extracting the embedded "
        "text layer with docling..."
    )
    text = parse_page_docling.invoke(
        {"pdf_path": pdf, "page": page, "use_ocr": False}
    )
    return {"text": text, "method": Method.PARSING.value}


def _node_parse_ocr(state: PipelineState) -> dict:
    """Parse the current page with docling and OCR.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        The page text and ``Method.OCR``.
    """
    cfg = _cfg()
    pdf = state["files"][state["file_idx"]]
    page = state["page"]
    _narrate(
        f"Page {page} — re-parsing with OCR at {cfg.pdf_parser.ocr.dpi} DPI..."
    )
    text = parse_page_docling.invoke(
        {"pdf_path": pdf, "page": page, "use_ocr": True}
    )
    return {"text": text, "method": Method.OCR.value}


def _node_judge(state: PipelineState) -> dict:
    """Judge the current candidate text and narrate the verdict.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        The boolean ``verdict``.
    """
    cfg = _cfg()
    page = state["page"]
    method = Method(state["method"])
    verdict = judge_quality(state["text"], page, cfg)
    if verdict.acceptable:
        label = "docling" if method is Method.PARSING else "OCR"
        _narrate(
            f"Page {page} — {label} output accepted "
            f"({len(state['text']):,} characters)"
        )
    elif method is Method.PARSING:
        _narrate(
            f"Page {page} — text layer rejected ({verdict.reason}); "
            f"escalating to OCR at {cfg.pdf_parser.ocr.dpi} DPI"
        )
    else:
        _narrate(
            f"Page {page} — OCR output failed the quality check "
            f"({verdict.reason}); falling back to VLM transcription"
        )
    return {"verdict": verdict.acceptable}


def _node_vlm(state: PipelineState) -> dict:
    """Transcribe the current page with the VLM.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        The page text and ``Method.VLM`` or ``Method.FAILED``.
    """
    pdf = state["files"][state["file_idx"]]
    page = state["page"]
    text = vlm_transcribe_page.invoke({"pdf_path": pdf, "page": page})
    if text.startswith("ERROR:"):
        _narrate(f"Page {page} — VLM transcription failed: {text}")
        return {"text": text, "method": Method.FAILED.value}
    _narrate(
        f"Page {page} — VLM transcription completed ({len(text):,} characters)"
    )
    return {"text": text, "method": Method.VLM.value}


def _page_already_saved(out_path: Path, heading: str) -> bool:
    """Check whether a page heading is already present in the output.

    Parameters
    ----------
    out_path : Path
        The combined output Markdown file.
    heading : str
        The page heading to look for (e.g. ``"## Page 7\\n"``).

    Returns
    -------
    bool
        True when the heading already exists in the file.
    """
    return out_path.exists() and heading in out_path.read_text(encoding="utf-8")


def _node_save(state: PipelineState) -> dict:
    """Save the current page and record statistics.

    The write is idempotent: in the default mode, if the page heading
    already exists in the output file (a node re-execution after a crash
    mid-save), the write is skipped so resumed runs never duplicate
    pages; in split-pages mode each page is written to its own
    ``page_<NNN>.md`` file with an overwriting write, which is
    idempotent by construction.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        Updated ``methods`` and the advanced ``page`` pointer.
    """
    cfg = _cfg()
    pdf = state["files"][state["file_idx"]]
    page = state["page"]
    method = Method(state["method"])
    out_path = Path(state["out_path"])

    heading = f"## Page {page}\n"
    body = f"*{state['text']}*" if method is Method.FAILED else state["text"]
    if state["split_pages"]:
        page_path = make_page_path.invoke(
            {
                "output_dir": str(out_path),
                "page": page,
                "page_count": state["page_count"],
            }
        )
        save_markdown.invoke(
            {
                "text": f"{heading}\n{body}",
                "output_path": page_path,
                "append": False,
            }
        )
    elif _page_already_saved(out_path, heading):
        _narrate(f"Page {page} — already saved, skipping write")
    else:
        save_markdown.invoke(
            {
                "text": f"{heading}\n{body}",
                "output_path": str(out_path),
                "append": True,
            }
        )
    # A re-executed save node may log the same page twice; that is rare
    # (crash between the write and the checkpoint) and only affects stats.
    log_page_stat(
        cfg.logging.dir,
        Path(pdf).name,
        cfg.pdf_parser.judge.model,
        cfg.pdf_parser.vlm.model,
        page,
        method,
    )
    update = {
        "methods": {**state["methods"], page: method.value},
        "page": page + 1,
    }
    _sync_bars({**state, **update})
    return update


def _node_next_file(state: PipelineState) -> dict:
    """Finalize the current file and advance the queue pointer.

    Parameters
    ----------
    state : PipelineState
        The current pipeline state.

    Returns
    -------
    dict
        Updated ``outcomes``, ``file_idx`` and the per-file ``fresh`` flag.
    """
    outcomes = state["outcomes"]
    if not state["skip"]:
        name = Path(state["files"][state["file_idx"]]).name
        line = f"- `{name}` — converted"
        if state["split_pages"]:
            line += f" (per-page files in `{state['out_path']}/`)"
        outcomes = [*outcomes, line]
    # ``methods`` is intentionally not reset here: ``load_file`` clears it
    # when the next file starts, and ``finalize`` still needs the last
    # file's mapping for the single-file report.
    update = {
        "outcomes": outcomes,
        "file_idx": state["file_idx"] + 1,
        "skip": False,
        "fresh": True,
    }
    _sync_bars({**state, **update})
    return update


def _build_report(state: PipelineState) -> str:
    """Assemble the final report string.

    Parameters
    ----------
    state : PipelineState
        The final pipeline state.

    Returns
    -------
    str
        The report (error line, single-file report, or batch summary).
    """
    if state["error"]:
        return f"Error: {state['error']}"
    if state["input_file"] is not None:
        converted = "has been converted to Markdown"
        out_label = "**Output path:**"
        if state["split_pages"]:
            converted += ", one Markdown file per page"
            out_label = "**Pages directory:**"
        lines = [
            f"The PDF file `{state['input_file']}` (pages "
            f"{state['first']}-{state['last']} of {state['page_count']}) "
            f"{converted}.",
            "",
            f"{out_label} `{state['out_path']}`",
            "",
            "**Conversion method per page:**",
        ]
        lines += [
            f"- Page {page}: {_METHOD_DISPLAY[Method(method)]}"
            for page, method in sorted(state["methods"].items())
        ]
        failed = [
            p for p, m in state["methods"].items() if Method(m) is Method.FAILED
        ]
        if failed:
            failed_pages = ", ".join(str(p) for p in sorted(failed))
            lines += ["", f"**Failed pages:** {failed_pages}"]
        return "\n".join(lines)
    return "\n".join(["Batch conversion finished:", *state["outcomes"]])


def _node_finalize(state: PipelineState) -> dict:
    """Assemble the final report.

    Parameters
    ----------
    state : PipelineState
        The final pipeline state.

    Returns
    -------
    dict
        The ``report`` string.
    """
    _close_bars()
    report = _build_report(state)
    logger.info("run finished:\n%s", report)
    return {"report": report}


# --------------------------------------------------------------------------
# Routers
# --------------------------------------------------------------------------


def _route_after_init(state: PipelineState) -> str:
    """Route from ``init_queue``: stop on error, otherwise load files."""
    return "finalize" if state["error"] or not state["files"] else "load_file"


def _route_after_load(state: PipelineState) -> str:
    """Route from ``load_file``: skip failed files, otherwise parse."""
    return "next_file" if state["skip"] else "parse"


def _route_after_judge(state: PipelineState) -> str:
    """Route from ``judge`` along the triage chain."""
    if state["verdict"]:
        return "save"
    return "parse_ocr" if Method(state["method"]) is Method.PARSING else "vlm"


def _route_after_save(state: PipelineState) -> str:
    """Route from ``save``: more pages, or the next file."""
    return "parse" if state["page"] <= state["last"] else "next_file"


def _route_after_next_file(state: PipelineState) -> str:
    """Route from ``next_file``: more files, or finalize."""
    return (
        "load_file" if state["file_idx"] < len(state["files"]) else "finalize"
    )


# --------------------------------------------------------------------------
# Graph assembly and public API
# --------------------------------------------------------------------------


def build_pipeline(checkpointer=None):
    """Build and compile the conversion pipeline graph.

    The compiled graph is a standard LangChain Runnable and may be
    embedded as a subgraph node into a larger LangGraph system (it then
    inherits the parent's checkpointer).

    Parameters
    ----------
    checkpointer : langgraph.checkpoint.base.BaseCheckpointSaver | None
        Checkpoint saver. When None, the graph is compiled without
        persistence (e.g. for embedding as a subgraph).

    Returns
    -------
    langgraph.graph.state.CompiledStateGraph
        The compiled pipeline graph.
    """
    builder = StateGraph(PipelineState)
    builder.add_node("init_queue", _node_init_queue)
    builder.add_node("load_file", _node_load_file)
    builder.add_node("parse", _node_parse)
    builder.add_node("parse_ocr", _node_parse_ocr)
    builder.add_node("judge", _node_judge)
    builder.add_node("vlm", _node_vlm)
    builder.add_node("save", _node_save)
    builder.add_node("next_file", _node_next_file)
    builder.add_node("finalize", _node_finalize)

    builder.add_edge(START, "init_queue")
    builder.add_conditional_edges(
        "init_queue",
        _route_after_init,
        {"load_file": "load_file", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "load_file",
        _route_after_load,
        {"parse": "parse", "next_file": "next_file"},
    )
    builder.add_edge("parse", "judge")
    builder.add_edge("parse_ocr", "judge")
    builder.add_conditional_edges(
        "judge",
        _route_after_judge,
        {"save": "save", "parse_ocr": "parse_ocr", "vlm": "vlm"},
    )
    builder.add_edge("vlm", "save")
    builder.add_conditional_edges(
        "save",
        _route_after_save,
        {"parse": "parse", "next_file": "next_file"},
    )
    builder.add_conditional_edges(
        "next_file",
        _route_after_next_file,
        {"load_file": "load_file", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


def _thread_id(
    input_file: str | Path | None,
    output_file: str | Path | None,
    start: int | None,
    end: int | None,
    split_pages: bool = False,
) -> str:
    """Derive a deterministic checkpoint thread id from the invocation.

    Parameters
    ----------
    input_file : str | Path | None
        Single input PDF, or None for batch mode.
    output_file : str | Path | None
        Output path of single-file mode.
    start : int | None
        First page of the range.
    end : int | None
        Last page of the range.
    split_pages : bool
        Per-page output mode; part of the key so split and combined
        runs never share a checkpoint thread.

    Returns
    -------
    str
        A stable thread id for ``--resume``.
    """
    key = "|".join(
        str(part) for part in (input_file, output_file, start, end, split_pages)
    )
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    return f"aipdf2md-{digest}"


def run(
    input_file: str | Path | None = None,
    output_file: str | Path | None = None,
    start: int | None = None,
    end: int | None = None,
    config_path: str | Path | None = None,
    resume: bool = False,
    split_pages: bool = False,
) -> str:
    """Convert PDF file(s) into Markdown.

    Loads environment variables from ``.env`` (overriding existing ones),
    loads the configuration, sets up logging, then runs the LangGraph
    pipeline. Without ``input_file`` the whole raw data directory is
    converted in batch mode. With ``resume=True`` the run continues from
    the last checkpoint of the deterministic thread id derived from the
    invocation.

    Parameters
    ----------
    input_file : str | Path | None, optional
        Single PDF to convert. None selects batch mode.
    output_file : str | Path | None, optional
        Output Markdown path for single-file mode. When omitted, the path
        is derived from ``pdf_parser.output_dir``.
    start : int | None, optional
        1-based first page (single-file mode). Defaults to the first page.
    end : int | None, optional
        1-based last page (single-file mode). Defaults to the last page.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.
    resume : bool, optional
        Continue from the last checkpoint of this invocation's thread.
        Every invocation has a deterministic thread id derived from its
        parameters, so a crashed run is resumed by repeating the same
        command with ``--resume``. Without ``--resume`` the run always
        starts fresh (existing output is overwritten).
    split_pages : bool, optional
        Write each converted page to its own Markdown file instead of
        appending all pages to one output file. ``output_file`` then
        names the pages directory in single-file mode; batch mode writes
        to ``<pdf_parser.output_dir>/<stem>/`` (one directory per
        catalog). Fresh runs overwrite
        the pages of the converted range and never delete other files.

    Returns
    -------
    str
        The conversion report (single file) or batch summary.
    """
    load_env()
    cfg = load_config(config_path)
    _set_cfg(cfg)
    setup_logging(
        cfg.logging.level,
        cfg.logging.dir,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
    )
    checkpoint_path = Path(str(cfg.pdf_parser.checkpoint))
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    thread_id = _thread_id(input_file, output_file, start, end, split_pages)
    config = {"configurable": {"thread_id": thread_id}}
    initial: PipelineState = {
        "files": [],
        "file_idx": 0,
        "page_count": 0,
        "first": 1,
        "last": 0,
        "out_path": "",
        "page": 0,
        "text": "",
        "method": "",
        "verdict": False,
        "methods": {},
        "outcomes": [],
        "input_file": str(input_file) if input_file is not None else None,
        "output_file": str(output_file) if output_file is not None else None,
        "start": start,
        "end": end,
        "split_pages": split_pages,
        "skip": False,
        "fresh": True,
        "error": "",
        "report": "",
    }
    logger.info("starting run with thread_id=%s (resume=%s)", thread_id, resume)
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as checkpointer:
        graph = build_pipeline(checkpointer)
        if resume:
            snapshot = graph.get_state(config)
            if snapshot.values and not snapshot.next:
                return (
                    "This run is already finished; nothing to resume. "
                    "Start without --resume for a fresh run."
                )
            result = graph.invoke(None, config)
        else:
            result = graph.invoke(initial, config)
    return str(result["report"])
