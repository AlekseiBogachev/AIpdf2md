"""Broken-page repair pass: detect, confirm, re-transcribe, replace.

Pages whose tables broke during conversion (collapsed tables, truncated
or missing order codes, vanished tables) are found by the deterministic
heuristics of :mod:`aipdf2md.pdf_parser.mdtables`, optionally confirmed
by an LLM, re-transcribed from the source PDF with the VLM, and
overwritten in place only when the new transcription is structurally
better. Overwritten originals are backed up under
``pdf_parser.repair.backup_dir``. The pass is a LangGraph ``StateGraph``
checkpointed with ``SqliteSaver`` into ``pdf_parser.checkpoint`` (thread ids
carry the ``repair-`` prefix), resumable with ``--resume``.
"""

import hashlib
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from omegaconf import DictConfig, OmegaConf
from pydantic import BaseModel, Field
from tqdm import tqdm

from aipdf2md.config import HeuristicsConfig, load_config, load_env
from aipdf2md.log import setup_logging
from aipdf2md.pdf_parser.mdtables import analyze_page
from aipdf2md.pdf_parser.pipeline import truncate_excerpt
from aipdf2md.pdf_parser.prompts import CONFIRM_PROMPT, REPAIR_JUDGE_PROMPT
from aipdf2md.pdf_parser.tools import (
    save_markdown,
    set_config,
    vlm_transcribe_page,
)
from aipdf2md.progress import StageBars

logger = logging.getLogger(__name__)

_PAGE_FILE_RE = re.compile(r"page_(\d+)\.md$")

_BARS: StageBars | None = None


def _sync_bars(state: "RepairState") -> None:
    """Update the progress bars from the pass state.

    Parameters
    ----------
    state : RepairState
        The current pass state.
    """
    if _BARS is None or not state["catalogs"]:
        return
    idx = min(state["catalog_idx"], len(state["catalogs"]) - 1)
    _BARS.sync(
        queue_total=len(state["catalogs"]),
        queue_done=state["catalog_idx"],
        item_total=len(state["candidates"]),
        item_done=state["page_idx"],
        item_desc=state["catalogs"][idx]["name"][:40],
    )


def _close_bars() -> None:
    """Close the progress bars, if any."""
    if _BARS is not None:
        _BARS.close()


class RepairState(TypedDict):
    """Serializable state of the repair pass.

    Attributes
    ----------
    catalogs : list[dict]
        Queue of catalogs to repair: ``name``, ``pages_dir`` and
        ``pdf_path`` ("" when the source PDF is missing).
    catalog_idx : int
        Index of the catalog being processed.
    candidates : list[dict]
        Flagged pages of the current catalog: ``page``, ``page_file``,
        ``triggers``.
    page_idx : int
        Index of the candidate being processed.
    confirmed : bool
        Confirm verdict for the current candidate.
    old_text, new_text : str
        Current page content and its VLM re-transcription.
    accepted : bool
        Old-vs-new comparison verdict for the current candidate.
    outcomes : list[str]
        Accumulated report lines.
    backup_stamp : str
        Timestamp naming the backup directory of this run.
    catalog_filter : str | None
        Optional single-catalog restriction.
    detect_only : bool
        Stop after detection (no confirm/VLM calls).
    manual_pages : list[int]
        Manually requested page numbers (skip detection and confirm).
    error : str
        Fatal error message, if any.
    report : str
        Final report assembled by the ``finalize`` node.
    """

    catalogs: list[dict]
    catalog_idx: int
    candidates: list[dict]
    page_idx: int
    confirmed: bool
    old_text: str
    new_text: str
    accepted: bool
    outcomes: list[str]
    backup_stamp: str
    catalog_filter: str | None
    detect_only: bool
    manual_pages: list[int]
    error: str
    report: str


class BrokenVerdict(BaseModel):
    """Confirm verdict for a heuristically flagged page."""

    broken: bool = Field(
        description="Whether the page's table content is genuinely broken."
    )
    reason: str = Field(description="Brief justification of the verdict.")


class AcceptVerdict(BaseModel):
    """Old-vs-new structural comparison verdict."""

    better: bool = Field(
        description="Whether NEW is structurally strictly better than OLD."
    )
    reason: str = Field(description="Brief justification of the verdict.")


_CFG: DictConfig | None = None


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
    """Inject the configuration for the nodes and the tools module.

    Parameters
    ----------
    cfg : DictConfig
        The configuration to share.
    """
    global _CFG
    _CFG = cfg
    set_config(cfg)


def _narrate(message: str) -> None:
    """Emit a user-facing status line and mirror it into the log.

    Parameters
    ----------
    message : str
        The status line to show and to log.
    """
    tqdm.write(message)
    logger.info(message)


def _warn(message: str) -> None:
    """Emit a user-facing warning and mirror it into the log.

    Parameters
    ----------
    message : str
        The warning to show and to log.
    """
    tqdm.write(f"WARNING: {message}")
    logger.warning(message)


# --------------------------------------------------------------------------
# Data manipulations (one function per manipulation)
# --------------------------------------------------------------------------


def list_catalogs(
    processed_dir: str,
    raw_dir: str,
    name_filter: str | None,
) -> list[dict]:
    """Build the catalog queue for the repair pass.

    Parameters
    ----------
    processed_dir : str
        Directory holding the ``<stem>_pages/`` page directories.
    raw_dir : str
        Directory holding the source PDFs.
    name_filter : str | None
        Restrict the queue to one catalog name (with or without the
        ``_pages`` suffix); None selects every catalog.

    Returns
    -------
    list[dict]
        Catalog entries with ``name``, ``pages_dir`` and ``pdf_path``
        ("" when the source PDF is missing).
    """
    processed = Path(processed_dir)
    queue = []
    for pages_dir in sorted(processed.glob("*_pages")):
        if not pages_dir.is_dir():
            continue
        name = pages_dir.name
        if name_filter is not None and name_filter not in (
            name,
            name.removesuffix("_pages"),
        ):
            continue
        pdf_path = Path(raw_dir) / f"{name.removesuffix('_pages')}.pdf"
        queue.append(
            {
                "name": name,
                "pages_dir": str(pages_dir),
                "pdf_path": str(pdf_path) if pdf_path.is_file() else "",
            }
        )
    logger.info("repair queue: %d catalog(s)", len(queue))
    return queue


def detect_candidates(
    pages_dir: str,
    thresholds: HeuristicsConfig | None = None,
) -> list[dict]:
    """Flag the suspicious pages of one catalog.

    Parameters
    ----------
    pages_dir : str
        Directory with ``page_<NNN>.md`` files.
    thresholds : HeuristicsConfig | None, optional
        Suspicion thresholds of the detector; defaults to the
        ``mdtables`` module constants.

    Returns
    -------
    list[dict]
        Candidates with ``page``, ``page_file`` and ``triggers``,
        sorted by page number.
    """
    candidates = []
    for page_file in sorted(Path(pages_dir).glob("page_*.md")):
        match = _PAGE_FILE_RE.search(page_file.name)
        if match is None:
            continue
        triggers = analyze_page(
            page_file.read_text(encoding="utf-8"), thresholds
        )
        if triggers:
            candidates.append(
                {
                    "page": int(match.group(1)),
                    "page_file": str(page_file),
                    "triggers": triggers,
                }
            )
    candidates.sort(key=lambda c: c["page"])
    return candidates


def manual_candidates(pages_dir: str, pages: list[int]) -> list[dict]:
    """Build candidates from a manual page list (detection bypassed).

    Parameters
    ----------
    pages_dir : str
        Directory with ``page_<NNN>.md`` files.
    pages : list[int]
        The manually requested page numbers.

    Returns
    -------
    list[dict]
        Candidates with ``page``, ``page_file`` and
        ``triggers=["manual"]`` for pages whose files exist.
    """
    candidates = []
    for page_file in sorted(Path(pages_dir).glob("page_*.md")):
        match = _PAGE_FILE_RE.search(page_file.name)
        if match is not None and int(match.group(1)) in pages:
            candidates.append(
                {
                    "page": int(match.group(1)),
                    "page_file": str(page_file),
                    "triggers": ["manual"],
                }
            )
    return candidates


def _make_structured_llm(cfg: DictConfig, schema: type[BaseModel]):
    """Build a structured-output judge LLM from the configuration.

    Parameters
    ----------
    cfg : DictConfig
        The configuration (``judge.*`` and ``provider.*`` sections).
    schema : type[BaseModel]
        The pydantic model of the verdict.

    Returns
    -------
    langchain_core.runnables.Runnable
        The structured-output runnable.
    """
    return ChatOpenAI(
        model=cfg.pdf_parser.judge.model,
        temperature=cfg.pdf_parser.judge.temperature,
        base_url=cfg.provider.base_url,
        max_tokens=cfg.pdf_parser.judge.max_tokens,
        timeout=cfg.pdf_parser.judge.timeout,
        max_retries=cfg.pdf_parser.judge.max_retries,
    ).with_structured_output(schema)


def confirm_broken(
    page_text: str,
    triggers: list[str],
    cfg: DictConfig,
) -> BrokenVerdict:
    """Confirm a flagged page as genuinely broken with an LLM judge.

    Parameters
    ----------
    page_text : str
        The current page content.
    triggers : list[str]
        The heuristic signals that flagged the page.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    BrokenVerdict
        The verdict; on any LLM failure the page counts as unconfirmed
        (left for a future run).
    """
    excerpt = truncate_excerpt(page_text, int(cfg.pdf_parser.judge.max_chars))
    prompt = (
        f"{CONFIRM_PROMPT}\n\nHeuristic signals: {', '.join(triggers)}\n"
        f"---\n{excerpt}\n---"
    )
    logger.debug("confirm prompt:\n%s", prompt)
    try:
        verdict = _make_structured_llm(cfg, BrokenVerdict).invoke(prompt)
    except Exception as exc:  # noqa: BLE001 - skip page on any failure
        logger.exception("confirm call failed")
        return BrokenVerdict(broken=False, reason=f"confirm failed: {exc}")
    logger.info(
        "confirm verdict: broken=%s (%s)", verdict.broken, verdict.reason
    )
    return verdict


def judge_repair(
    old_text: str, new_text: str, cfg: DictConfig
) -> AcceptVerdict:
    """Compare the old and new page versions with an LLM judge.

    Parameters
    ----------
    old_text, new_text : str
        The current page content and its VLM re-transcription.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    AcceptVerdict
        The verdict; on any LLM failure the old version is kept.
    """
    max_chars = int(cfg.pdf_parser.judge.max_chars)
    prompt = (
        f"{REPAIR_JUDGE_PROMPT}\n\nOLD page:\n---\n"
        f"{truncate_excerpt(old_text, max_chars)}\n---\n\nNEW page:\n---\n"
        f"{truncate_excerpt(new_text, max_chars)}\n---"
    )
    logger.debug("repair judge prompt:\n%s", prompt)
    try:
        verdict = _make_structured_llm(cfg, AcceptVerdict).invoke(prompt)
    except Exception as exc:  # noqa: BLE001 - keep original on failure
        logger.exception("repair judge call failed")
        return AcceptVerdict(better=False, reason=f"judge failed: {exc}")
    logger.info(
        "repair judge verdict: better=%s (%s)", verdict.better, verdict.reason
    )
    return verdict


def backup_page(page_file: str, backup_root: str, stamp: str) -> Path:
    """Copy a page file into the run's backup directory.

    Parameters
    ----------
    page_file : str
        The page file about to be overwritten.
    backup_root : str
        Backup root directory (``paths.repair_backup_dir``).
    stamp : str
        Timestamp naming this run's backup subdirectory.

    Returns
    -------
    Path
        The backup file path.
    """
    source = Path(page_file)
    target = Path(backup_root) / stamp / source.parent.name / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    logger.info("backup: %s -> %s", source, target)
    return target


def rewrite_page(page_file: str, new_body: str) -> None:
    """Overwrite a page file, preserving its ``## Page N`` heading line.

    Parameters
    ----------
    page_file : str
        The page file to rewrite.
    new_body : str
        The replacement body (the VLM re-transcription).
    """
    path = Path(page_file)
    heading = path.read_text(encoding="utf-8").splitlines()[0]
    save_markdown.invoke(
        {
            "text": f"{heading}\n\n{new_body}",
            "output_path": str(path),
            "append": False,
        }
    )


def build_report(state: RepairState) -> str:
    """Assemble the final repair report.

    Parameters
    ----------
    state : RepairState
        The final pass state.

    Returns
    -------
    str
        The report string.
    """
    if state["error"]:
        return f"Error: {state['error']}"
    title = (
        "Broken-page detection finished (detect-only):"
        if state["detect_only"]
        else "Broken-page repair finished:"
    )
    return "\n".join([title, *state["outcomes"]])


# --------------------------------------------------------------------------
# Graph nodes
# --------------------------------------------------------------------------


def _node_init_queue(state: RepairState) -> dict:
    """Build the catalog queue.

    Parameters
    ----------
    state : RepairState
        The initial state.

    Returns
    -------
    dict
        Updated ``catalogs``, ``catalog_idx`` and possibly ``error``.
    """
    cfg = _cfg()
    catalogs = list_catalogs(
        str(cfg.pdf_parser.output_dir),
        str(cfg.pdf_parser.input_dir),
        state["catalog_filter"],
    )
    if not catalogs:
        return {
            "catalogs": [],
            "error": "no catalogs matched "
            f"{state['catalog_filter'] or cfg.pdf_parser.output_dir}",
        }
    return {"catalogs": catalogs, "catalog_idx": 0}


def _node_detect(state: RepairState) -> dict:
    """Flag the suspicious pages of the current catalog.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        The ``candidates`` list and updated ``outcomes``.
    """
    cfg = _cfg()
    catalog = state["catalogs"][state["catalog_idx"]]
    outcomes = list(state["outcomes"])
    if state["manual_pages"]:
        candidates = manual_candidates(
            catalog["pages_dir"], state["manual_pages"]
        )
        missing = sorted(
            set(state["manual_pages"]) - {c["page"] for c in candidates}
        )
        if missing:
            _warn(f"{catalog['name']}: no page files for {missing}")
        _narrate(f"{catalog['name']}: {len(candidates)} manual candidate(s)")
        if state["detect_only"]:
            outcomes.append(
                f"- `{catalog['name']}` — {len(candidates)} manual "
                "candidate(s) (detect-only)"
            )
            candidates = []
        return {"candidates": candidates, "page_idx": 0, "outcomes": outcomes}
    _narrate(f"Detecting broken pages in {catalog['name']}...")
    candidates = detect_candidates(
        catalog["pages_dir"],
        OmegaConf.to_object(cfg.pdf_parser.repair.heuristics),
    )
    if not candidates:
        outcomes.append(f"- `{catalog['name']}` — no suspicious pages")
    elif state["detect_only"]:
        outcomes.append(
            f"- `{catalog['name']}` — {len(candidates)} candidate(s):"
        )
        outcomes += [
            f"  - page {c['page']} ({Path(c['page_file']).name}): "
            f"{', '.join(c['triggers'])}"
            for c in candidates
        ]
        candidates = []
    elif not catalog["pdf_path"]:
        _warn(
            f"{catalog['name']}: source PDF missing, "
            f"{len(candidates)} candidate(s) cannot be repaired"
        )
        outcomes.append(
            f"- `{catalog['name']}` — {len(candidates)} candidate(s), "
            "skipped (source PDF missing)"
        )
        candidates = []
    else:
        _narrate(f"{catalog['name']}: {len(candidates)} candidate(s) flagged")
    return {"candidates": candidates, "page_idx": 0, "outcomes": outcomes}


def _node_confirm(state: RepairState) -> dict:
    """Confirm the current candidate as genuinely broken.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        ``confirmed``, ``old_text`` and updated ``outcomes``.
    """
    cfg = _cfg()
    candidate = state["candidates"][state["page_idx"]]
    old_text = Path(candidate["page_file"]).read_text(encoding="utf-8")
    triggers = candidate["triggers"]
    if (
        "manual" in triggers
        or "collapsed_table" in triggers
        or "sparse_table" in triggers
    ):
        # Manual pages: the user IS the confirmation. Collapsed tables:
        # a structural certainty (a single digit-dense giant cell), and
        # an LLM verdict on a truncated excerpt only adds false alarms.
        # Sparse tables: the defect mechanism is image glyphs (○/●/√)
        # invisible to text heuristics and to the text judge alike —
        # only the VLM adjudicates, and the accept gate keeps the
        # original when the cells are genuinely empty.
        return {"confirmed": True, "old_text": old_text}
    if not cfg.pdf_parser.repair.confirm_with_llm:
        return {"confirmed": True, "old_text": old_text}
    verdict = confirm_broken(old_text, candidate["triggers"], cfg)
    if verdict.broken:
        _narrate(
            f"{Path(candidate['page_file']).name} — confirmed broken "
            f"({verdict.reason})"
        )
        return {"confirmed": True, "old_text": old_text}
    _narrate(
        f"{Path(candidate['page_file']).name} — false alarm ({verdict.reason})"
    )
    return {"confirmed": False, "old_text": old_text}


def _node_repair(state: RepairState) -> dict:
    """Re-transcribe the current page from the source PDF with the VLM.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        The ``new_text``.
    """
    catalog = state["catalogs"][state["catalog_idx"]]
    candidate = state["candidates"][state["page_idx"]]
    _narrate(
        f"{catalog['name']} page {candidate['page']} — "
        "re-transcribing with the VLM..."
    )
    new_text = vlm_transcribe_page.invoke(
        {"pdf_path": catalog["pdf_path"], "page": candidate["page"]}
    )
    return {"new_text": new_text}


def _node_accept(state: RepairState) -> dict:
    """Decide whether the re-transcription replaces the original.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        The ``accepted`` verdict.
    """
    new_text = state["new_text"]
    if new_text.startswith("ERROR:"):
        _narrate(f"VLM re-transcription failed: {new_text}")
        return {"accepted": False}
    verdict = judge_repair(state["old_text"], new_text, _cfg())
    return {"accepted": verdict.better}


def _node_replace(state: RepairState) -> dict:
    """Replace the page (with backup) or keep the original.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        Updated ``outcomes``.
    """
    cfg = _cfg()
    catalog = state["catalogs"][state["catalog_idx"]]
    candidate = state["candidates"][state["page_idx"]]
    name = Path(candidate["page_file"]).name
    outcomes = list(state["outcomes"])
    if state["accepted"]:
        backup_page(
            candidate["page_file"],
            str(cfg.pdf_parser.repair.backup_dir),
            state["backup_stamp"],
        )
        rewrite_page(candidate["page_file"], state["new_text"])
        _narrate(f"{name} — repaired and replaced (original backed up)")
        outcomes.append(
            f"- `{catalog['name']}` page {candidate['page']} — repaired"
        )
    else:
        outcomes.append(
            f"- `{catalog['name']}` page {candidate['page']} — kept "
            "the original"
        )
    return {"outcomes": outcomes}


def _node_page_next(state: RepairState) -> dict:
    """Advance to the next candidate page.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        The advanced ``page_idx``.
    """
    update = {"page_idx": state["page_idx"] + 1}
    _sync_bars({**state, **update})
    return update


def _node_next_catalog(state: RepairState) -> dict:
    """Advance to the next catalog.

    Parameters
    ----------
    state : RepairState
        The current state.

    Returns
    -------
    dict
        The advanced ``catalog_idx``.
    """
    update = {"catalog_idx": state["catalog_idx"] + 1}
    _sync_bars({**state, **update})
    return update


def _node_finalize(state: RepairState) -> dict:
    """Assemble the final report.

    Parameters
    ----------
    state : RepairState
        The final state.

    Returns
    -------
    dict
        The ``report`` string.
    """
    report = build_report(state)
    _close_bars()
    logger.info("repair run finished:\n%s", report)
    return {"report": report}


# --------------------------------------------------------------------------
# Routers
# --------------------------------------------------------------------------


def _route_after_init(state: RepairState) -> str:
    """Route from ``init_queue``: stop on error, otherwise detect."""
    return "finalize" if state["error"] or not state["catalogs"] else "detect"


def _route_after_detect(state: RepairState) -> str:
    """Route from ``detect``: no candidates means the catalog is done."""
    return "next_catalog" if not state["candidates"] else "confirm"


def _route_after_confirm(state: RepairState) -> str:
    """Route from ``confirm``: repair only confirmed pages."""
    return "repair" if state["confirmed"] else "page_next"


def _route_after_page_next(state: RepairState) -> str:
    """Route from ``page_next``: more candidates, or the next catalog."""
    return (
        "confirm"
        if state["page_idx"] < len(state["candidates"])
        else "next_catalog"
    )


def _route_after_next_catalog(state: RepairState) -> str:
    """Route from ``next_catalog``: more catalogs, or finalize."""
    return (
        "detect"
        if state["catalog_idx"] < len(state["catalogs"])
        else "finalize"
    )


# --------------------------------------------------------------------------
# Graph assembly and public API
# --------------------------------------------------------------------------


def build_repair(checkpointer=None):
    """Build and compile the repair graph.

    Parameters
    ----------
    checkpointer : langgraph.checkpoint.base.BaseCheckpointSaver | None
        Checkpoint saver. When None, the graph is compiled without
        persistence.

    Returns
    -------
    langgraph.graph.state.CompiledStateGraph
        The compiled repair graph.
    """
    builder = StateGraph(RepairState)
    builder.add_node("init_queue", _node_init_queue)
    builder.add_node("detect", _node_detect)
    builder.add_node("confirm", _node_confirm)
    builder.add_node("repair", _node_repair)
    builder.add_node("accept", _node_accept)
    builder.add_node("replace", _node_replace)
    builder.add_node("page_next", _node_page_next)
    builder.add_node("next_catalog", _node_next_catalog)
    builder.add_node("finalize", _node_finalize)

    builder.add_edge(START, "init_queue")
    builder.add_conditional_edges(
        "init_queue",
        _route_after_init,
        {"detect": "detect", "finalize": "finalize"},
    )
    builder.add_conditional_edges(
        "detect",
        _route_after_detect,
        {"confirm": "confirm", "next_catalog": "next_catalog"},
    )
    builder.add_conditional_edges(
        "confirm",
        _route_after_confirm,
        {"repair": "repair", "page_next": "page_next"},
    )
    builder.add_edge("repair", "accept")
    builder.add_edge("accept", "replace")
    builder.add_edge("replace", "page_next")
    builder.add_conditional_edges(
        "page_next",
        _route_after_page_next,
        {"confirm": "confirm", "next_catalog": "next_catalog"},
    )
    builder.add_conditional_edges(
        "next_catalog",
        _route_after_next_catalog,
        {"detect": "detect", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


def _thread_id(
    catalog_filter: str | None,
    detect_only: bool,
    pages: list[int] | None,
) -> str:
    """Derive a deterministic checkpoint thread id from the invocation.

    Parameters
    ----------
    catalog_filter : str | None
        Single-catalog restriction.
    detect_only : bool
        Detection-only mode.
    pages : list[int] | None
        Manual page list.

    Returns
    -------
    str
        A stable thread id for ``--resume``.
    """
    key = "|".join(str(part) for part in (catalog_filter, detect_only, pages))
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    return f"repair-{digest}"


def run(
    catalog: str | None = None,
    detect_only: bool = False,
    pages: list[int] | None = None,
    config_path: str | Path | None = None,
    resume: bool = False,
) -> str:
    """Detect and repair broken pages of the converted catalogs.

    Loads environment variables from ``.env`` (overriding existing
    ones), loads the configuration, sets up logging, then runs the
    repair graph. With ``resume=True`` the run continues from the last
    checkpoint of the deterministic thread id derived from the
    invocation.

    Parameters
    ----------
    catalog : str | None, optional
        Restrict the run to one catalog name (with or without the
        ``_pages`` suffix). None processes every catalog under
        ``pdf_parser.output_dir``.
    detect_only : bool, optional
        Stop after detection: no confirm/VLM calls, nothing is
        overwritten. The candidate list goes to the report and the log.
    pages : list[int] | None, optional
        Manually requested page numbers (requires ``catalog``): detection
        and the confirm step are skipped — the user is the confirmation.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.
    resume : bool, optional
        Continue from the last checkpoint of this invocation's thread.

    Returns
    -------
    str
        The repair report.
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

    global _BARS
    _BARS = StageBars("Repairing catalogs", "catalog", "page")

    thread_id = _thread_id(catalog, detect_only, pages)
    config = {"configurable": {"thread_id": thread_id}}
    initial: RepairState = {
        "catalogs": [],
        "catalog_idx": 0,
        "candidates": [],
        "page_idx": 0,
        "confirmed": False,
        "old_text": "",
        "new_text": "",
        "accepted": False,
        "outcomes": [],
        "backup_stamp": datetime.now().strftime("%Y%m%dT%H%M%S"),
        "catalog_filter": catalog,
        "detect_only": detect_only,
        "manual_pages": pages or [],
        "error": "",
        "report": "",
    }
    logger.info(
        "starting repair run with thread_id=%s (resume=%s)", thread_id, resume
    )
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as checkpointer:
        graph = build_repair(checkpointer)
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
