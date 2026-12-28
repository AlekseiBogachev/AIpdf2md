# Architecture

[Documentation index](README.md)

This document describes implementation boundaries and extension points.
For command behavior, see [Pipeline usage](usage.md); for runtime recovery,
see [Operations](operations.md).

## Package boundaries

The package is importable. The CLI is a thin Click group, and business logic
lives in stage modules so the workflow can be embedded in larger agents.

| Module | Responsibility |
|---|---|
| `aipdf2md.cli` | CLI entry point and option validation; no pipeline business logic |
| `aipdf2md.pdf_parser.pipeline` | Conversion graph, page triage, output writes and conversion reports |
| `aipdf2md.pdf_parser.judge` | Quality/confirm/accept verdict models and `chat`/`jev` backends |
| `aipdf2md.pdf_parser.repair` | Broken-page detection, confirmation, VLM repair, backup and replacement |
| `aipdf2md.pdf_parser.mdtables` | Markdown pipe-table parsing and structural heuristics |
| `aipdf2md.pdf_parser.tools` | Importable LangChain tools used by conversion |
| `aipdf2md.pdf_parser.prompts` | English chat/Jev judge and VLM prompts |
| `aipdf2md.json_extractor.cards` | Catalog-card page selection, building, loading and persistence |
| `aipdf2md.json_extractor.pipeline` | Extraction graph, parallel page work, record assembly and JSONL writes |
| `aipdf2md.json_extractor.schema` | `CatalogCard`, `TableExtraction`, `ToolRecord` and related Pydantic models |
| `aipdf2md.json_extractor.normalize` | Deterministic raw-cell value and unit normalization |
| `aipdf2md.json_extractor.validate` | Schema, semantic, duplicate and coverage validation |
| `aipdf2md.json_extractor.prompts` | English card/table/page-fallback prompts |
| `aipdf2md.config` | OmegaConf dataclass-schema configuration and `.env` loading |
| `aipdf2md.data_layout` | Shared catalog discovery and artifact path rules |
| `aipdf2md.text` | Symmetric head-and-tail excerpt truncation |
| `aipdf2md.progress` | Shared repair/extraction tqdm bars rebuilt from state |
| `aipdf2md.log` | Rotating logs and cumulative conversion statistics |

## LangGraph integration

Conversion, repair and extraction are compiled `StateGraph` pipelines.
LangGraph provides:

- node-boundary checkpoints and resume;
- optional LangSmith tracing without custom instrumentation;
- state history through `graph.get_state_history(config)` for debugging or
  controlled forks;
- node events through `graph.stream()` for external monitors;
- composability through standard LangChain Runnable interfaces.

`build_pipeline()` returns a compiled conversion graph that can be embedded
as a subgraph or wrapped for another agent. Checkpoint identity and
recovery behavior are defined in
[Checkpoints and resume](operations.md#checkpoints-and-resume).

## Conversion graph

The conversion pipeline combines the file queue, page loop and quality
triage:

```mermaid
flowchart TD
    START --> INIT[init_queue: build file queue]
    INIT -->|files found| LOAD[load_file: inspect_pdf + bounds]
    INIT -->|error / empty| FIN[finalize: report]
    LOAD -->|skip: warning| NEXTF[next_file]
    LOAD -->|ok| PARSE["parse: docling, no OCR"]
    PARSE --> JUDGE{judge: verdict chat or Jev}
    JUDGE -->|acceptable| SAVE["save: idempotent page write + CSV"]
    JUDGE -->|reject| POCR["parse_ocr: docling + OCR"]
    POCR --> JUDGE
    JUDGE -->|reject again| VLM[vlm: VLM transcription]
    VLM --> SAVE
    SAVE -->|page <= last| PARSE
    SAVE -->|range done| NEXTF
    NEXTF -->|more files| LOAD
    NEXTF -->|queue done| FIN
    FIN --> END
```

The judge evaluates docling candidates. The VLM is a separate final
fallback configured by `pdf_parser.vlm.model`.

## Repair graph

Repair separates candidate iteration from catalog iteration. Rejected
repairs follow the keep-original path:

```mermaid
flowchart TD
    START --> INIT[init_queue: catalogs of pages dirs]
    INIT -->|error / empty| FIN[finalize: report]
    INIT --> DETECT[detect: mdtables heuristics]
    DETECT -->|candidate| CONFIRM[confirm: judge verdict]
    DETECT -->|none / detect-only| NEXTC[next_catalog]
    CONFIRM -->|broken| REPAIR[repair: VLM re-transcribe]
    CONFIRM -->|false alarm| PAGEN[page_next]
    REPAIR --> ACCEPT[accept: old vs new]
    ACCEPT --> REPLACE{replace: accepted?}
    REPLACE -->|yes| WRITE[backup + overwrite in place]
    REPLACE -->|not better / VLM error| KEEP[keep original]
    WRITE --> PAGEN
    KEEP --> PAGEN
    PAGEN -->|more pages| CONFIRM
    PAGEN -->|candidate list done| NEXTC
    NEXTC -->|more catalogs| DETECT
    NEXTC --> FIN --> END
```

The structural signatures and user-facing confirm exceptions are listed in
[Repair](usage.md#repair).

## Extraction graph

```mermaid
flowchart TD
    START --> INIT[init_queue: catalogs of the Markdown root]
    INIT --> CARD[load_card: card file or lazy build]
    CARD --> PAGES[init_pages: table-bearing pages]
    PAGES -->|pages| PROCESS["process_pages: parallel pages; sequential chunks per page"]
    PROCESS -->|call failure| FAIL[(failures.jsonl)]
    PAGES -->|no pages| NEXTC[next_catalog]
    PROCESS --> NEXTC
    NEXTC -->|more catalogs| CARD
    NEXTC --> FIN[finalize: report] --> END
```

## Extraction implementation

Each page is a LangChain Runnable executed through
`Runnable.batch_as_completed`. `max_concurrency` is set from
`json_extractor.extract.concurrency`, so results arrive in completion order
and each page is a separate LangChain run.

Workers parse tables, call the model, normalize values and assemble page
results without writing files. The main thread writes each completed page's
records, failures and audit through idempotent per-page replacement.

Card backfill fills missing series facts. Page-level material and
cutting-condition context is merged only into tool records. Header-only
tables are detected during page scanning and represented by explicit
`empty` audit entries without model calls.

Operational concurrency is documented in
[Parallelism and file writes](operations.md#parallelism-and-file-writes);
artifact formats are documented in [Data formats](data-formats.md).

## Judge architecture

The judge is shared by conversion and repair, but is not used by cards,
extraction or validation.

| Backend | Implementation | Verdict data |
|---|---|---|
| `chat` | OpenAI-compatible `ChatOpenAI.with_structured_output` | Boolean verdict and free-text reason |
| `jev` | `langchain-typesafe.TypeSafeClassifier`, a LangChain `BaseDecisionModel` | `noul` probability and diagnostic `choice` |

`judge.max_chars`, `judge.timeout` and `judge.max_retries` apply to both
backends. The chat model and generation settings are configured separately
from Jev.

### Jev requests

Jev is a non-generative decision model. Each request sends structured state
and two typed questions to `<judge.jev.base_url>/v1/systemone`:

- a `Noul` question whose probability answers the positive stage verdict;
- a `Choice` question that names the defect, reason or improvement.

State shapes are respectively:

```text
{"page": ..., "markdown": ...}
{"heuristics": [...], "markdown": ...}
{"old": ..., "new": ...}
```

The positive verdict is
`noul >= pdf_parser.judge.jev.threshold`; the default threshold is `0.5`.
Reasons are formatted deterministically, for example:

```text
jev noul=0.04 (< 0.5); defect=missing_content (0.92); model=typesafe/jev-1.16
```

Successful responses supply a pinned model snapshot. Failed calls without
a snapshot use the configured alias for statistics. Invocation, HTTP,
response-validation and response-adaptation failures return the negative
stage verdict; configuration loading occurs before this fail-safe applies.

### Verdict call sites

- **Conversion quality (`judge_quality`):** `acceptable` decides whether a
  docling candidate is coherent and complete, including intact tables and
  untruncated order codes. Rejection follows `parsing → ocr → vlm`. The Jev
  `defect` choice is one of `mojibake`, `garbled_text`, `collapsed_table`,
  `missing_content` or `other`.
- **Repair confirmation (`confirm_broken`):** `broken` decides whether a
  heuristic candidate is genuinely unusable. False alarms are skipped
  without VLM calls. The diagnostic `reason` choice is `broken_table`,
  `truncated_codes`, `toc_scramble`, `other` or `none`.
- **Repair acceptance (`judge_repair`):** `better` decides whether the new
  page is structurally strictly better without losing old content.
  Rejection keeps the original. The `improvement` choice is
  `tables_better`, `codes_complete`, `symbols_filled`, `not_better` or
  `other`.

Chat backends return the equivalent booleans through `JUDGE_PROMPT`,
`CONFIRM_PROMPT` and `REPAIR_JUDGE_PROMPT`. Jev uses the corresponding
`JEV_*` prompt set.

## LangChain tools

The conversion tools are decorated with `@tool` and can be imported by
other agents:

| Tool | Description |
|---|---|
| `inspect_pdf` | Checks a PDF and returns its page count through pypdfium2 |
| `parse_page_docling` | Converts one page with docling, with or without OCR |
| `vlm_transcribe_page` | Rasterizes a page and transcribes it with a VLM |
| `make_output_path` | Builds the default combined-output path |
| `make_pages_dir` | Builds the default batch split-pages directory |
| `make_page_path` | Builds a zero-padded per-page path |
| `save_markdown` | Writes or appends Markdown |

## Current scope and roadmap

The implemented workflow ends at validated Markdown and JSONL artifacts.
Linking Markdown tables to database records through a future `enrich` stage
and constructing the downstream RAG/agent are integration roadmap items,
not current CLI stages.
