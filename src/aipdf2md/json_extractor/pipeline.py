"""Markdown → JSONL extraction pipeline (LangGraph).

One record per tooling position is extracted from the converted
catalog pages: deterministic code (``mdtables``) parses the pipe
tables, the LLM only adds semantics (table classification and column/row
mapping, structured output per table chunk). Results stream into
``<json_extractor.output_dir>/<catalog>/records.jsonl`` with idempotent
per-page block writes; failed LLM calls land in
``<json_extractor.output_dir>/<catalog>/failures.jsonl``
(``--retry-failed`` reprocesses exactly those pages); a per-page audit
trail goes to ``<json_extractor.output_dir>/<catalog>/pages.jsonl`` for
the coverage cross-check of ``aipdf2md validate``. Header-only tables
are not sent to the LLM: they produce explicit ``empty`` audit entries,
which legitimately explain why a table-bearing page has no records.

Pages of a catalog are independent and extracted in parallel: each page
is a LangChain ``Runnable`` executed through
``Runnable.batch_as_completed`` with
``max_concurrency = json_extractor.extract.concurrency``. Workers never
write files; the main thread consumes completed pages and persists each
page's block (single writer for the JSONL files). The graph is
checkpointed with ``SqliteSaver`` into ``json_extractor.checkpoint``
(thread ids carry the ``extract-`` prefix), resumable with
``--resume``; checkpoint granularity is one catalog.
"""

import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from omegaconf import DictConfig
from tqdm import tqdm

from aipdf2md.config import load_config, load_env
from aipdf2md.data_layout import (
    audit_path,
    card_path,
    failures_path,
    records_path,
    select_catalogs,
)
from aipdf2md.json_extractor.cards import (
    build_card,
    load_card,
    page_file_for,
    save_card,
)
from aipdf2md.json_extractor.normalize import normalize_unit, normalize_value
from aipdf2md.json_extractor.prompts import (
    EXTRACT_TABLE_PROMPT,
    PAGE_FALLBACK_PROMPT,
)
from aipdf2md.json_extractor.schema import (
    CatalogCard,
    Parameter,
    TableExtraction,
    ToolRecord,
)
from aipdf2md.log import setup_logging
from aipdf2md.pdf_parser.mdtables import (
    find_tables,
    is_collapsed_table,
    strip_tables,
)
from aipdf2md.progress import StageBars
from aipdf2md.text import truncate_excerpt

logger = logging.getLogger(__name__)

_PAGE_FILE_RE = re.compile(r"page_(\d+)\.md$")

_BARS: StageBars | None = None


def _sync_bars(state: "ExtractState", item_done: int = 0) -> None:
    """Update the progress bars from the pipeline state.

    Parameters
    ----------
    state : ExtractState
        The current pipeline state.
    item_done : int, optional
        Number of pages finished in the current catalog.
    """
    if _BARS is None or not state["catalogs"]:
        return
    idx = min(state["catalog_idx"], len(state["catalogs"]) - 1)
    _BARS.sync(
        queue_total=len(state["catalogs"]),
        queue_done=state["catalog_idx"],
        item_total=len(state["pages"]),
        item_done=item_done,
        item_desc=state["catalogs"][idx]["name"][:40],
    )


def _close_bars() -> None:
    """Close the progress bars, if any."""
    if _BARS is not None:
        _BARS.close()


#: table_kind -> record_kind mapping.
_RECORD_KIND = {
    "product": "tool",
    "spare_parts": "spare_part",
    "cutting_conditions": "cutting_conditions",
}

#: Record fields backfilled from the card's series entry when null.
_BACKFILL_FIELDS = (
    "tool_type",
    "operation",
    "standard",
    "tool_material",
    "designation",
)


class ExtractState(TypedDict):
    """Serializable state of the extraction pipeline.

    Attributes
    ----------
    catalogs : list[dict]
        Queue of catalogs: ``name``, ``pages_dir``, ``jsonl_path``,
        ``failures_path``, ``audit_path``, ``card_path`` (each file
        inside ``<json_extractor.output_dir>/<catalog>/``).
    catalog_idx : int
        Index of the catalog being processed.
    card : dict
        The current catalog card (``CatalogCard.model_dump()``).
    pages : list[int]
        Page numbers to process in the current catalog.
    counts : dict
        Run-wide record counts per record kind.
    outcomes : list[str]
        Accumulated report lines.
    catalog_filter : str | None
        Optional single-catalog restriction.
    limit : int | None
        Optional cap on processed pages per catalog in normal extraction;
        ignored in retry-failed mode.
    retry_failed : bool
        Process only the pages listed in the failures files.
    error : str
        Fatal error message, if any.
    report : str
        Final report assembled by the ``finalize`` node.
    """

    catalogs: list[dict]
    catalog_idx: int
    card: dict
    pages: list[int]
    counts: dict
    outcomes: list[str]
    catalog_filter: str | None
    limit: int | None
    retry_failed: bool
    error: str
    report: str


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
    processed_dir: str | Path,
    extraction_dir: str | Path,
    name_filter: str | None,
) -> list[dict]:
    """Build the catalog queue for the extraction run.

    Parameters
    ----------
    processed_dir : str | Path
        Markdown root holding the ``<catalog>/page_NNN.md`` directories.
    extraction_dir : str | Path
        Root directory of the JSON outputs (one subdirectory per
        catalog).
    name_filter : str | None
        Restrict the queue to one catalog name; None selects every
        catalog.

    Returns
    -------
    list[dict]
        Catalog entries with ``name``, ``pages_dir``, ``jsonl_path``,
        ``failures_path``, ``audit_path`` and ``card_path``.
    """
    queue = []
    for name, pages_dir in select_catalogs(processed_dir, name_filter):
        queue.append(
            {
                "name": name,
                "pages_dir": str(pages_dir),
                "jsonl_path": str(records_path(extraction_dir, name)),
                "failures_path": str(failures_path(extraction_dir, name)),
                "audit_path": str(audit_path(extraction_dir, name)),
                "card_path": str(card_path(extraction_dir, name)),
            }
        )
    logger.info("extract queue: %d catalog(s)", len(queue))
    return queue


def read_jsonl(path: str | Path) -> list[dict]:
    """Read a JSONL file into a list of dicts.

    Parameters
    ----------
    path : str | Path
        The JSONL file (missing file yields an empty list).

    Returns
    -------
    list[dict]
        The parsed lines.
    """
    source = Path(path)
    if not source.is_file():
        return []
    return [
        json.loads(line)
        for line in source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def write_jsonl(path: str | Path, records: list[dict]) -> Path:
    """Write dicts as a JSONL file.

    Parameters
    ----------
    path : str | Path
        Destination file (parents are created).
    records : list[dict]
        The lines to write.

    Returns
    -------
    Path
        The written path.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return target


def replace_page_lines(
    path: str | Path,
    page: int,
    new_lines: list[dict],
) -> None:
    """Rewrite one page's block of a JSONL file (idempotent write).

    Every existing line with ``"page" == page`` is dropped and the new
    lines are appended, so a re-run never duplicates a page.

    Parameters
    ----------
    path : str | Path
        The JSONL file.
    page : int
        The page whose lines are replaced.
    new_lines : list[dict]
        The page's new lines (possibly empty).
    """
    kept = [record for record in read_jsonl(path) if record.get("page") != page]
    write_jsonl(path, [*kept, *new_lines])


def render_table(header: list[str], rows: list[list[str]]) -> str:
    """Render parsed table cells back into Markdown pipe-table text.

    Rows are padded to the header width so the model sees a regular
    table.

    Parameters
    ----------
    header : list[str]
        The header cells.
    rows : list[list[str]]
        The body rows.

    Returns
    -------
    str
        The Markdown table.
    """
    width = len(header)
    padded = [row + [""] * (width - len(row)) for row in rows]
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
        *("| " + " | ".join(row[:width]) + " |" for row in padded),
    ]
    return "\n".join(lines)


def find_table_pages(pages_dir: str | Path) -> list[int]:
    """List the table-bearing page numbers of a catalog.

    Parameters
    ----------
    pages_dir : str | Path
        Directory with ``page_<NNN>.md`` files.

    Returns
    -------
    list[int]
        Sorted page numbers containing at least one pipe table.
    """
    pages = []
    for page_file in sorted(Path(pages_dir).glob("page_*.md")):
        match = _PAGE_FILE_RE.search(page_file.name)
        if match and find_tables(page_file.read_text(encoding="utf-8")):
            pages.append(int(match.group(1)))
    return pages


def failure_pages(failures_path: str | Path) -> list[int]:
    """List the distinct page numbers of a failures JSONL file.

    Parameters
    ----------
    failures_path : str | Path
        The catalog's ``failures.jsonl`` file.

    Returns
    -------
    list[int]
        Sorted unique page numbers.
    """
    return sorted({entry["page"] for entry in read_jsonl(failures_path)})


def build_chunks(page_text: str, max_rows: int) -> list[dict]:
    """Split a page into extraction chunks (one per table row-range).

    Long tables are chunked into row ranges of ``max_rows`` with the
    header kept; a structurally broken (collapsed) table yields one
    ``broken`` chunk routed to the page-fallback prompt.

    Parameters
    ----------
    page_text : str
        The full page text.
    max_rows : int
        Maximum rows per chunk (``extract.max_rows_per_call``).

    Returns
    -------
    list[dict]
        Chunks with ``table_index``, ``chunk_index``, ``n_chunks``,
        ``row_offset``, ``header``, ``rows`` and ``broken``.
    """
    chunks = []
    for table in find_tables(page_text):
        if is_collapsed_table(table):
            chunks.append(
                {
                    "table_index": table.index,
                    "chunk_index": 0,
                    "n_chunks": 1,
                    "row_offset": 0,
                    "header": [],
                    "rows": [],
                    "broken": True,
                }
            )
            continue
        if not table.rows:
            continue
        n_chunks = (len(table.rows) + max_rows - 1) // max_rows
        for chunk_index, start in enumerate(
            range(0, len(table.rows), max_rows)
        ):
            chunks.append(
                {
                    "table_index": table.index,
                    "chunk_index": chunk_index,
                    "n_chunks": n_chunks,
                    "row_offset": start,
                    "header": table.header,
                    "rows": table.rows[start : start + max_rows],
                    "broken": False,
                }
            )
    return chunks


def empty_table_audits(page_text: str) -> list[dict]:
    """Build audit entries for header-only tables skipped by extraction.

    Non-collapsed tables without body rows need no LLM call and
    legitimately produce no records. They are recorded explicitly as
    ``empty`` so the coverage check does not have to infer this from an
    empty audit list. Collapsed tables follow the fallback-chunk path in
    :func:`build_chunks` and are not included here.

    Parameters
    ----------
    page_text : str
        The full page text.

    Returns
    -------
    list[dict]
        ``{"index": table_index, "kind": "empty"}`` entries in source
        table order.
    """
    return [
        {"index": table.index, "kind": "empty"}
        for table in find_tables(page_text)
        if not is_collapsed_table(table) and not table.rows
    ]


def match_series(card: CatalogCard, page_text: str) -> list[str]:
    """Find the card's series codes mentioned on a page.

    Parameters
    ----------
    card : CatalogCard
        The catalog card.
    page_text : str
        The page text.

    Returns
    -------
    list[str]
        The series codes found (in card order).
    """
    return [code for code in card.series_map if code in page_text]


def card_slice(card: CatalogCard, page_text: str) -> dict:
    """Build the card slice for an extraction prompt.

    Parameters
    ----------
    card : CatalogCard
        The catalog card.
    page_text : str
        The page text (used to match the relevant series).

    Returns
    -------
    dict
        The slice: domain, material groups, units glossary and the
        matched series entries.
    """
    return {
        "domain": card.domain,
        "material_groups": card.material_groups,
        "units_glossary": card.units_glossary,
        "matched_series": {
            code: card.series_map[code].model_dump()
            for code in match_series(card, page_text)
        },
    }


def manufacturer_from_name(catalog: str) -> str | None:
    """Guess the manufacturer brand from a catalog directory name.

    Parameters
    ----------
    catalog : str
        The catalog id.

    Returns
    -------
    str | None
        The brand, or None when the name carries none.
    """
    lowered = catalog.lower()
    for brand in ("gesac", "tactic"):
        if brand in lowered:
            return brand.upper()
    return None


def resolve_series(
    model_series: str | None,
    card: CatalogCard,
    page_series: list[str],
    page_text: str,
) -> tuple[str | None, str | None]:
    """Validate the model-given series against the card and the page.

    A series is accepted only when the catalog card knows it or it is
    printed on the page itself; otherwise it is dropped with a warning
    (the model sometimes hallucinates a series, e.g. from a column
    letter). With no model-given series, a single card series matched
    on the page is used.

    Parameters
    ----------
    model_series : str | None
        The series the extraction model returned.
    card : CatalogCard
        The catalog card.
    page_series : list[str]
        Card series codes found on the page.
    page_text : str
        The full page text.

    Returns
    -------
    tuple[str | None, str | None]
        The accepted series (or None) and an optional warning.
    """
    if model_series is not None:
        if model_series in card.series_map or model_series in page_text:
            return model_series, None
        return None, (
            f"series {model_series!r} dropped: neither in the catalog "
            "card nor printed on the page"
        )
    if len(page_series) == 1:
        return page_series[0], None
    return None, None


def make_record_id(
    catalog: str,
    page: int,
    table_index: int,
    row_index: int,
    article: str,
) -> str:
    """Build the deterministic record id.

    Parameters
    ----------
    catalog : str
        Catalog id.
    page, table_index, row_index : int
        Record provenance.
    article : str
        The record's identifier.

    Returns
    -------
    str
        The first 16 hex chars of the sha1.
    """
    key = f"{catalog}|{page}|{table_index}|{row_index}|{article}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def summarize_conditions(extraction: TableExtraction) -> str:
    """Compress a cutting-conditions extraction into a short string.

    Parameters
    ----------
    extraction : TableExtraction
        The conditions-table extraction.

    Returns
    -------
    str
        Up to ~200 characters like ``D6R0.5: f=4000 мм/мин, S=6500
        об/мин, ae=2.85 мм, ap=0.12 мм`` ("" when there are no items).
    """
    parts = []
    for item in extraction.items[:3]:
        params = ", ".join(
            f"{p.name}={p.raw}" + (f" {p.unit}" if p.unit else "")
            for p in item.parameters
        )
        parts.append(f"{item.article}: {params}" if params else item.article)
    summary = "; ".join(parts)
    return summary[:200]


def records_from_extraction(
    extraction: TableExtraction,
    *,
    catalog: str,
    page: int,
    page_file_name: str,
    table_index: int,
    row_offset: int,
    card: CatalogCard,
    page_series: list[str],
    page_text: str,
    manufacturer: str,
) -> list[ToolRecord]:
    """Assemble typed records from one table extraction.

    Parameters
    ----------
    extraction : TableExtraction
        The LLM's table extraction.
    catalog : str
        Catalog id.
    page : int
        1-based page number.
    page_file_name : str
        The page file name.
    table_index : int
        0-based table ordinal on the page.
    row_offset : int
        The chunk's first row within the table.
    card : CatalogCard
        The catalog card (series backfill source).
    page_series : list[str]
        Card series codes matched on the page.
    page_text : str
        The full page text (series validation source).
    manufacturer : str
        Resolved manufacturer.

    Returns
    -------
    list[ToolRecord]
        The assembled records (empty for non-record table kinds).
    """
    kind = _RECORD_KIND.get(extraction.table_kind)
    if kind is None:
        return []
    series, series_warning = resolve_series(
        extraction.series, card, page_series, page_text
    )
    entry = card.series_map.get(series) if series else None
    records = []
    for item_idx, item in enumerate(extraction.items):
        article = item.article.strip()
        warnings = list(extraction.warnings)
        if series_warning is not None:
            warnings.append(series_warning)
        if not article:
            warnings.append("empty article")
        parameters = [
            Parameter(
                name=p.name.strip(),
                value=normalize_value(p.raw),
                unit=normalize_unit(p.unit),
                raw=p.raw,
            )
            # Empty cells are meaningless parameters; filter them in
            # code rather than trust the model to skip them.
            for p in item.parameters
            if p.raw.strip()
        ]
        fields = {f: getattr(extraction, f) for f in _BACKFILL_FIELDS}
        filled = []
        for field in _BACKFILL_FIELDS:
            if fields[field] is None and entry is not None:
                value = getattr(entry, field)
                if value is not None:
                    fields[field] = value
                    filled.append(field)
        records.append(
            ToolRecord(
                id=make_record_id(
                    catalog, page, table_index, row_offset + item_idx, article
                ),
                article=article,
                catalog=catalog,
                page=page,
                source_page_file=page_file_name,
                table_index=table_index,
                manufacturer=manufacturer,
                record_kind=kind,
                series=series,
                workpiece_materials=extraction.workpiece_materials,
                compatible_tools=extraction.compatible_tools,
                cutting_conditions=(
                    extraction.cutting_conditions if kind == "tool" else None
                ),
                filled_from_card=filled or None,
                warnings=warnings,
                parameters=parameters,
                **fields,
            )
        )
    return records


def build_table_prompt(
    block: dict,
    *,
    catalog: str,
    page: int,
    page_file_name: str,
    page_context: str,
    slice_json: str,
) -> str:
    """Compose the extraction prompt for one table chunk.

    Parameters
    ----------
    block : dict
        The chunk (see ``build_chunks``).
    catalog : str
        Catalog id.
    page : int
        1-based page number.
    page_file_name : str
        The page file name.
    page_context : str
        The page's text context (tables removed).
    slice_json : str
        The card slice as JSON.

    Returns
    -------
    str
        The prompt.
    """
    first, last = (
        block["row_offset"] + 1,
        block["row_offset"] + len(block["rows"]),
    )
    return (
        f"{EXTRACT_TABLE_PROMPT}\n\n"
        f"Catalog: {catalog}\n"
        f"Catalog card slice (JSON): {slice_json}\n"
        f"Page: {page} (file {page_file_name})\n"
        f"Page context (headings and text; tables removed):\n"
        f"---\n{page_context}\n---\n"
        f"Table #{block['table_index']} "
        f"(chunk {block['chunk_index'] + 1} of {block['n_chunks']}, "
        f"rows {first}-{last}):\n"
        f"---\n{render_table(block['header'], block['rows'])}\n---"
    )


def build_fallback_prompt(
    page_text: str,
    *,
    catalog: str,
    page: int,
    page_file_name: str,
    slice_json: str,
    max_chars: int,
) -> str:
    """Compose the page-fallback prompt for a broken table.

    Parameters
    ----------
    page_text : str
        The full raw page text.
    catalog : str
        Catalog id.
    page : int
        1-based page number.
    page_file_name : str
        The page file name.
    slice_json : str
        The card slice as JSON.
    max_chars : int
        Truncation limit for the page text.

    Returns
    -------
    str
        The prompt.
    """
    return (
        f"{PAGE_FALLBACK_PROMPT}\n\n"
        f"Catalog: {catalog}\n"
        f"Catalog card slice (JSON): {slice_json}\n"
        f"Page: {page} (file {page_file_name})\n"
        f"Raw page text:\n---\n"
        f"{truncate_excerpt(page_text, max_chars)}\n---"
    )


def extract_chunk(prompt: str, cfg: DictConfig) -> TableExtraction:
    """Run one structured-output extraction call.

    Parameters
    ----------
    prompt : str
        The composed prompt.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    TableExtraction
        The extraction.
    """
    llm = ChatOpenAI(
        model=cfg.json_extractor.model,
        temperature=cfg.json_extractor.temperature,
        base_url=cfg.provider.base_url,
        max_tokens=cfg.json_extractor.max_tokens,
        timeout=cfg.json_extractor.timeout,
        max_retries=cfg.json_extractor.max_retries,
    ).with_structured_output(TableExtraction)
    return llm.invoke(prompt)


def scan_page(
    page: int,
    catalog: dict,
    card: CatalogCard,
    cfg: DictConfig,
) -> dict:
    """Parse one page into extraction chunks and context.

    Parameters
    ----------
    page : int
        1-based page number.
    catalog : dict
        The catalog queue entry.
    card : CatalogCard
        The catalog card.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    dict
        ``page``, ``page_file_name``, ``page_text``, ``blocks``,
        ``empty_tables``, ``page_context`` and ``page_series``.
    """
    page_file = page_file_for(catalog["pages_dir"], page)
    page_text = page_file.read_text(encoding="utf-8")
    return {
        "page": page,
        "page_file_name": page_file.name,
        "page_text": page_text,
        "blocks": build_chunks(
            page_text, int(cfg.json_extractor.extract.max_rows_per_call)
        ),
        "empty_tables": empty_table_audits(page_text),
        "page_context": truncate_excerpt(
            strip_tables(page_text),
            int(cfg.json_extractor.extract.max_context_chars),
        ),
        "page_series": match_series(card, page_text),
    }


def build_block_prompt(
    block: dict,
    *,
    scan: dict,
    catalog: dict,
    slice_json: str,
    cfg: DictConfig,
) -> str:
    """Compose the prompt for one chunk (table or page fallback).

    Parameters
    ----------
    block : dict
        The chunk (see ``build_chunks``).
    scan : dict
        The page scan (see ``scan_page``).
    catalog : dict
        The catalog queue entry.
    slice_json : str
        The card slice as JSON.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    str
        The prompt.
    """
    if block["broken"]:
        return build_fallback_prompt(
            scan["page_text"],
            catalog=catalog["name"],
            page=scan["page"],
            page_file_name=scan["page_file_name"],
            slice_json=slice_json,
            max_chars=int(cfg.json_extractor.extract.max_context_chars),
        )
    return build_table_prompt(
        block,
        catalog=catalog["name"],
        page=scan["page"],
        page_file_name=scan["page_file_name"],
        page_context=scan["page_context"],
        slice_json=slice_json,
    )


def extract_block(
    block: dict,
    *,
    scan: dict,
    catalog: dict,
    slice_json: str,
    cfg: DictConfig,
) -> tuple[TableExtraction | None, dict | None]:
    """Run one table chunk through the LLM (catch-and-continue).

    Parameters
    ----------
    block : dict
        The chunk (see ``build_chunks``).
    scan : dict
        The page scan (see ``scan_page``).
    catalog : dict
        The catalog queue entry.
    slice_json : str
        The card slice as JSON.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    tuple[TableExtraction | None, dict | None]
        The extraction, or None plus a ``failures.jsonl`` entry on any
        LLM failure.
    """
    page = scan["page"]
    prompt = build_block_prompt(
        block, scan=scan, catalog=catalog, slice_json=slice_json, cfg=cfg
    )
    logger.debug("extract prompt for page %d:\n%s", page, prompt)
    try:
        return extract_chunk(prompt, cfg), None
    except Exception as exc:  # noqa: BLE001 - catch-and-continue
        logger.exception("extract call failed for page %d", page)
        failure = {
            "page": page,
            "table_index": block["table_index"],
            "chunk_index": block["chunk_index"],
            "error": str(exc),
            "failed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _warn(
            f"{catalog['name']} page {page} table "
            f"#{block['table_index']} — extraction failed ({exc}); "
            "reprocess with --retry-failed"
        )
        return None, failure


def assemble_block(
    extraction: TableExtraction,
    block: dict,
    *,
    scan: dict,
    catalog: dict,
    card: CatalogCard,
) -> tuple[list[dict], list[str], list[dict]]:
    """Assemble typed records from one extraction.

    Parameters
    ----------
    extraction : TableExtraction
        The LLM's table extraction.
    block : dict
        The chunk (see ``build_chunks``).
    scan : dict
        The page scan (see ``scan_page``).
    catalog : dict
        The catalog queue entry.
    card : CatalogCard
        The catalog card (series backfill source).

    Returns
    -------
    tuple[list[dict], list[str], list[dict]]
        Serialized records, extraction material labels and
        cutting-conditions summary entries of this chunk.
    """
    manufacturer = (
        card.manufacturer
        or manufacturer_from_name(catalog["name"])
        or "unknown"
    )
    records = records_from_extraction(
        extraction,
        catalog=catalog["name"],
        page=scan["page"],
        page_file_name=scan["page_file_name"],
        table_index=block["table_index"],
        row_offset=block["row_offset"],
        card=card,
        page_series=scan["page_series"],
        page_text=scan["page_text"],
        manufacturer=manufacturer,
    )
    logger.info(
        "page %d table #%d (%s): %d record(s)",
        scan["page"],
        block["table_index"],
        extraction.table_kind,
        len(records),
    )
    conditions: list[dict] = []
    if extraction.table_kind == "cutting_conditions":
        summary = summarize_conditions(extraction)
        if summary:
            conditions.append({"series": extraction.series, "text": summary})
    return (
        [r.model_dump() for r in records],
        list(extraction.material_groups or []),
        conditions,
    )


def extract_page_blocks(
    scan: dict,
    *,
    catalog: dict,
    card: CatalogCard,
    cfg: DictConfig,
) -> dict:
    """Extract all chunks of a scanned page sequentially.

    Parameters
    ----------
    scan : dict
        The page scan (see ``scan_page``).
    catalog : dict
        The catalog queue entry.
    card : CatalogCard
        The catalog card.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    dict
        ``records``, ``materials``, ``conditions``, ``failures`` and
        ``table_kinds`` (per-chunk entries plus per-table ``empty``
        entries, sorted by table index).
    """
    slice_json = json.dumps(
        card_slice(card, scan["page_text"]), ensure_ascii=False
    )
    records: list[dict] = []
    materials: list[str] = []
    conditions: list[dict] = []
    failures: list[dict] = []
    table_kinds: list[dict] = list(scan.get("empty_tables", []))
    for block in scan["blocks"]:
        extraction, failure = extract_block(
            block, scan=scan, catalog=catalog, slice_json=slice_json, cfg=cfg
        )
        if extraction is None:
            table_kinds.append(
                {"index": block["table_index"], "kind": "failed"}
            )
            if failure is not None:
                failures.append(failure)
            continue
        table_kinds.append(
            {"index": block["table_index"], "kind": extraction.table_kind}
        )
        block_records, block_materials, block_conditions = assemble_block(
            extraction, block, scan=scan, catalog=catalog, card=card
        )
        records.extend(block_records)
        if block_materials:
            materials = sorted({*materials, *block_materials})
        conditions.extend(block_conditions)
    table_kinds.sort(key=lambda entry: entry["index"])
    return {
        "records": records,
        "materials": materials,
        "conditions": conditions,
        "failures": failures,
        "table_kinds": table_kinds,
    }


def merge_page_context(
    records: list[dict],
    materials: list[str],
    conditions: list[dict],
) -> list[dict]:
    """Merge page-level context into tool records.

    Parameters
    ----------
    records : list[dict]
        The page's records (model dumps).
    materials : list[str]
        Material-group labels found on the page.
    conditions : list[dict]
        ``series`` + text summaries of the page's conditions tables.

    Returns
    -------
    list[dict]
        Copies of the records with page-level ``workpiece_materials``
        and ``cutting_conditions`` filled where still null.
    """
    merged = [dict(r) for r in records]
    for record in merged:
        if (
            record["record_kind"] == "tool"
            and record["workpiece_materials"] is None
            and materials
        ):
            record["workpiece_materials"] = materials
        if (
            record["record_kind"] == "tool"
            and record["cutting_conditions"] is None
            and conditions
        ):
            matched = [
                c
                for c in conditions
                if c["series"] is None or c["series"] == record["series"]
            ]
            if matched:
                record["cutting_conditions"] = matched[0]["text"]
    return merged


def process_page(task: dict) -> dict:
    """Process one page end-to-end without touching output files.

    This is the per-page worker runnable executed in parallel by the
    ``process_pages`` node.

    Parameters
    ----------
    task : dict
        ``catalog`` (queue entry), ``card`` (card dict) and ``page``.

    Returns
    -------
    dict
        ``page``, ``records``, ``failures`` and ``tables`` (per-chunk
        audit entries plus per-table ``empty`` entries).
    """
    cfg = _cfg()
    catalog = task["catalog"]
    card = CatalogCard.model_validate(task["card"])
    scan = scan_page(task["page"], catalog, card, cfg)
    extracted = extract_page_blocks(scan, catalog=catalog, card=card, cfg=cfg)
    records = merge_page_context(
        extracted["records"],
        extracted["materials"],
        extracted["conditions"],
    )
    return {
        "page": scan["page"],
        "records": records,
        "failures": extracted["failures"],
        "tables": extracted["table_kinds"],
    }


def audit_line(
    page: int,
    tables: list[dict],
    records: int,
    failed_chunks: int,
) -> dict:
    """Build one page's audit entry.

    Parameters
    ----------
    page : int
        Page number.
    tables : list[dict]
        Per-chunk audit entries of the page, plus per-table ``empty``
        entries for header-only tables.
    records : int
        Number of records written for the page.
    failed_chunks : int
        Number of failed chunks of the page.

    Returns
    -------
    dict
        The audit line for the catalog's ``pages.jsonl``.
    """
    return {
        "page": page,
        "tables": tables,
        "records": records,
        "failed_chunks": failed_chunks,
        "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def write_page_result(catalog: dict, result: dict) -> None:
    """Write one completed page's JSONL blocks (main-thread writer).

    ``replace_page_lines`` is a read-modify-write of a whole JSONL file,
    so all writes go through the main thread; per-page replacement
    makes them idempotent and order-independent.

    Parameters
    ----------
    catalog : dict
        The catalog queue entry.
    result : dict
        A page result (see ``process_page``).
    """
    page = result["page"]
    replace_page_lines(catalog["jsonl_path"], page, result["records"])
    replace_page_lines(catalog["failures_path"], page, result["failures"])
    replace_page_lines(
        catalog["audit_path"],
        page,
        [
            audit_line(
                page,
                result["tables"],
                len(result["records"]),
                len(result["failures"]),
            )
        ],
    )


def build_report(state: ExtractState) -> str:
    """Assemble the final extraction report.

    Parameters
    ----------
    state : ExtractState
        The final state.

    Returns
    -------
    str
        The report string.
    """
    if state["error"]:
        return f"Error: {state['error']}"
    counts = state["counts"]
    total = sum(counts.values())
    kinds = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    return "\n".join(
        [
            f"Extraction finished: {total} record(s) ({kinds or 'none'}).",
            *state["outcomes"],
        ]
    )


# --------------------------------------------------------------------------
# Graph nodes
# --------------------------------------------------------------------------


def _node_init_queue(state: ExtractState) -> dict:
    """Build the catalog queue.

    Parameters
    ----------
    state : ExtractState
        The initial state.

    Returns
    -------
    dict
        Updated ``catalogs``, ``catalog_idx`` and possibly ``error``.
    """
    cfg = _cfg()
    catalogs = list_catalogs(
        cfg.json_extractor.input_dir,
        cfg.json_extractor.output_dir,
        state["catalog_filter"],
    )
    if not catalogs:
        return {
            "catalogs": [],
            "error": "no catalogs matched "
            f"{state['catalog_filter'] or cfg.json_extractor.input_dir}",
        }
    return {"catalogs": catalogs, "catalog_idx": 0}


def _node_load_card(state: ExtractState) -> dict:
    """Load the current catalog's card (lazily building a missing one).

    Parameters
    ----------
    state : ExtractState
        The current state.

    Returns
    -------
    dict
        The ``card`` dict.
    """
    cfg = _cfg()
    catalog = state["catalogs"][state["catalog_idx"]]
    path = Path(catalog["card_path"])
    if path.is_file():
        card = load_card(path)
        _narrate(f"{catalog['name']} — card loaded")
    else:
        _narrate(f"{catalog['name']} — building the missing card...")
        try:
            card = build_card(catalog["name"], catalog["pages_dir"], cfg)
            save_card(card, path)
        except Exception as exc:  # noqa: BLE001 - minimal card fallback
            _warn(
                f"{catalog['name']} — card build failed ({exc}); "
                "extracting with a minimal card"
            )
            card = CatalogCard(catalog=catalog["name"])
    return {"card": card.model_dump()}


def _node_init_pages(state: ExtractState) -> dict:
    """Build the page list of the current catalog.

    Parameters
    ----------
    state : ExtractState
        The current state.

    Returns
    -------
    dict
        The ``pages`` list.
    """
    catalog = state["catalogs"][state["catalog_idx"]]
    if state["retry_failed"]:
        pages = failure_pages(catalog["failures_path"])
        _narrate(f"{catalog['name']} — retrying {len(pages)} failed page(s)")
    else:
        pages = find_table_pages(catalog["pages_dir"])
        if state["limit"] is not None:
            pages = pages[: state["limit"]]
        _narrate(
            f"{catalog['name']} — {len(pages)} table-bearing page(s) to extract"
        )
    return {"pages": pages}


def _node_process_pages(state: ExtractState) -> dict:
    """Extract the current catalog's pages in parallel.

    Each page is one LangChain ``Runnable`` run; ``batch_as_completed``
    yields results in completion order, and the main thread writes each
    completed page's block and advances the progress bar. Pages are
    sequential inside a page (chunks), parallel across pages, bounded by
    ``json_extractor.extract.concurrency``. An exception escaping a page
    worker becomes a page failure entry (``table_index``/``chunk_index``
    ``-1``) so the run continues and ``--retry-failed`` reprocesses the
    page.

    Parameters
    ----------
    state : ExtractState
        The current state.

    Returns
    -------
    dict
        Updated ``counts``.
    """
    cfg = _cfg()
    catalog = state["catalogs"][state["catalog_idx"]]
    pages = state["pages"]
    concurrency = max(1, int(cfg.json_extractor.extract.concurrency))
    counts = dict(state["counts"])
    page_work = RunnableLambda(process_page).with_config(
        run_name="extract_page"
    )
    tasks = [
        {"catalog": catalog, "card": state["card"], "page": page}
        for page in pages
    ]
    done = 0
    _sync_bars(state, item_done=done)
    for idx, result in page_work.batch_as_completed(
        tasks,
        config={"max_concurrency": concurrency},
        return_exceptions=True,
    ):
        page = pages[idx]
        if isinstance(result, Exception):
            logger.exception("page %d worker crashed", page, exc_info=result)
            _warn(
                f"{catalog['name']} page {page} — page worker failed "
                f"({result}); reprocess with --retry-failed"
            )
            result = {
                "page": page,
                "records": [],
                "failures": [
                    {
                        "page": page,
                        "table_index": -1,
                        "chunk_index": -1,
                        "error": str(result),
                        "failed_at": datetime.now().strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                    }
                ],
                "tables": [],
            }
        write_page_result(catalog, result)
        for record in result["records"]:
            kind = record["record_kind"]
            counts[kind] = counts.get(kind, 0) + 1
        _narrate(
            f"{catalog['name']} page {page} — "
            f"{len(result['records'])} record(s), "
            f"{len(result['failures'])} failed chunk(s)"
        )
        done += 1
        _sync_bars(state, item_done=done)
    return {"counts": counts}


def _node_next_catalog(state: ExtractState) -> dict:
    """Advance to the next catalog and record the outcome.

    Parameters
    ----------
    state : ExtractState
        The current state.

    Returns
    -------
    dict
        The advanced ``catalog_idx`` and updated ``outcomes``.
    """
    catalog = state["catalogs"][state["catalog_idx"]]
    records = len(read_jsonl(catalog["jsonl_path"]))
    outcomes = [
        *state["outcomes"],
        f"- `{catalog['name']}` — {records} record(s) in "
        f"`{catalog['jsonl_path']}`",
    ]
    update = {
        "outcomes": outcomes,
        "catalog_idx": state["catalog_idx"] + 1,
    }
    _sync_bars({**state, **update}, item_done=len(state["pages"]))
    return update


def _node_finalize(state: ExtractState) -> dict:
    """Assemble the final report.

    Parameters
    ----------
    state : ExtractState
        The final state.

    Returns
    -------
    dict
        The ``report`` string.
    """
    report = build_report(state)
    _close_bars()
    logger.info("extract run finished:\n%s", report)
    return {"report": report}


# --------------------------------------------------------------------------
# Routers
# --------------------------------------------------------------------------


def _route_after_init(state: ExtractState) -> str:
    """Route from ``init_queue``: stop on error, otherwise load cards."""
    return (
        "finalize" if state["error"] or not state["catalogs"] else "load_card"
    )


def _route_after_init_pages(state: ExtractState) -> str:
    """Route from ``init_pages``: skip catalogs without pages."""
    return "process_pages" if state["pages"] else "next_catalog"


def _route_after_next_catalog(state: ExtractState) -> str:
    """Route from ``next_catalog``: more catalogs, or finalize."""
    return (
        "load_card"
        if state["catalog_idx"] < len(state["catalogs"])
        else "finalize"
    )


# --------------------------------------------------------------------------
# Graph assembly and public API
# --------------------------------------------------------------------------


def build_extract(checkpointer=None):
    """Build and compile the extraction graph.

    Parameters
    ----------
    checkpointer : langgraph.checkpoint.base.BaseCheckpointSaver | None
        Checkpoint saver. When None, the graph is compiled without
        persistence.

    Returns
    -------
    langgraph.graph.state.CompiledStateGraph
        The compiled extraction graph.
    """
    builder = StateGraph(ExtractState)
    builder.add_node("init_queue", _node_init_queue)
    builder.add_node("load_card", _node_load_card)
    builder.add_node("init_pages", _node_init_pages)
    builder.add_node("process_pages", _node_process_pages)
    builder.add_node("next_catalog", _node_next_catalog)
    builder.add_node("finalize", _node_finalize)

    builder.add_edge(START, "init_queue")
    builder.add_conditional_edges(
        "init_queue",
        _route_after_init,
        {"load_card": "load_card", "finalize": "finalize"},
    )
    builder.add_edge("load_card", "init_pages")
    builder.add_conditional_edges(
        "init_pages",
        _route_after_init_pages,
        {"process_pages": "process_pages", "next_catalog": "next_catalog"},
    )
    builder.add_edge("process_pages", "next_catalog")
    builder.add_conditional_edges(
        "next_catalog",
        _route_after_next_catalog,
        {"load_card": "load_card", "finalize": "finalize"},
    )
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


def _thread_id(
    catalog_filter: str | None,
    limit: int | None,
    retry_failed: bool,
) -> str:
    """Derive a deterministic checkpoint thread id from the invocation.

    Parameters
    ----------
    catalog_filter : str | None
        Single-catalog restriction.
    limit : int | None
        Normal-extraction page cap per catalog; ignored in retry-failed
        mode.
    retry_failed : bool
        Retry-failed mode.

    Returns
    -------
    str
        A stable thread id for ``--resume``.
    """
    key = "|".join(str(part) for part in (catalog_filter, limit, retry_failed))
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    return f"extract-{digest}"


def run(
    catalog: str | None = None,
    limit: int | None = None,
    retry_failed: bool = False,
    config_path: str | Path | None = None,
    resume: bool = False,
) -> str:
    """Extract tooling records from the converted catalogs into JSONL.

    Loads environment variables from ``.env`` (overriding existing
    ones), loads the configuration, sets up logging, then runs the
    extraction graph. With ``resume=True`` the run continues from the
    last checkpoint of the deterministic thread id derived from the
    invocation.

    Parameters
    ----------
    catalog : str | None, optional
        Restrict the run to one catalog name.
    limit : int | None, optional
        Process at most this many table-bearing pages per catalog during
        normal extraction (pilot runs). Ignored with ``retry_failed``.
    retry_failed : bool, optional
        Reprocess only the pages listed in the catalogs' failures
        files.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.
    resume : bool, optional
        Continue from the last checkpoint of this invocation's thread.
        Catalog, limit and retry mode define the id; ``config_path`` and
        configuration contents do not.

    Returns
    -------
    str
        The extraction report.
    """
    load_env()
    cfg = load_config(config_path)
    global _CFG, _BARS
    _CFG = cfg
    _BARS = StageBars("Extracting catalogs", "catalog", "page")
    setup_logging(
        cfg.logging.level,
        cfg.logging.dir,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
    )
    checkpoint_path = Path(str(cfg.json_extractor.checkpoint))
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    thread_id = _thread_id(catalog, limit, retry_failed)
    config = {"configurable": {"thread_id": thread_id}}
    initial: ExtractState = {
        "catalogs": [],
        "catalog_idx": 0,
        "card": {},
        "pages": [],
        "counts": {},
        "outcomes": [],
        "catalog_filter": catalog,
        "limit": limit,
        "retry_failed": retry_failed,
        "error": "",
        "report": "",
    }
    logger.info(
        "starting extract run with thread_id=%s (resume=%s)", thread_id, resume
    )
    with SqliteSaver.from_conn_string(str(checkpoint_path)) as checkpointer:
        graph = build_extract(checkpointer)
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
