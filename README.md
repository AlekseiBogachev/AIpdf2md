# AIpdf2md

An LLM-powered data-preparation workflow for technical tooling catalogs:
it converts PDF documents into clean Markdown files, repairs pages whose
tables broke during conversion, and extracts structured tooling records
(JSONL) destined for a relational or NoSQL database. The Markdown feeds a
RAG system; the database and the RAG together serve as data sources for a
technologist's assistant agent. It is designed for documents with complex
layouts (tables, images) and possibly corrupted text layers, such as the
STRATEC tooling catalogs (GESAC, TACTIC).

## The data preparation pipeline

```mermaid
flowchart LR
    PDF[PDF catalogs] --> CONVERT[convert: PDF to Markdown]
    CONVERT --> REPAIR[repair: fix broken pages]
    REPAIR --> CARDS[cards: catalog cards]
    CARDS --> EXTRACT[extract: Markdown to JSONL]
    EXTRACT --> VALIDATE[validate: gate]
    VALIDATE --> DB[(relational / NoSQL DB)]
    CONVERT -. future .-> ENRICH[enrich: link tables to records]
    ENRICH -.-> RAG[(RAG)]
    DB -.-> AGENT[technologist's assistant agent]
    RAG -.-> AGENT
```

- **`convert`** — each page goes through a quality triage chain (docling,
  docling+OCR, VLM transcription) with a quality judge (a chat LLM or
  Jev, see [Judge backends](#judge-backends)). See
  [PDF to Markdown conversion](#pdf-to-markdown-conversion).
- **`repair`** — deterministic heuristics find pages with broken tables;
  the judge confirms candidates, they are re-transcribed from the source
  PDFs and replaced only when structurally better. See [Repairing broken
  pages](#repairing-broken-pages).
- **`cards`** — per-catalog context cards (manufacturer, series map,
  units legend), reviewable before extraction. See [Catalog
  cards](#catalog-cards).
- **`extract`** — one structured record per tooling position, streamed
  into per-catalog JSONL. See [JSON extraction](#json-extraction).
- **`validate`** — schema, cross-record and coverage checks with an
  exit-code gate for DB loads. See [Validating
  JSONL](#validating-jsonl).

## Data layout

All workflow data lives under `data/` (gitignored):

```
data/
├── raw/
│   └── <catalog>.pdf                  # source PDFs
├── interim/
│   ├── checkpoints.sqlite             # convert + repair checkpoints
│   ├── json_extractor.sqlite          # extraction checkpoints
│   └── repair_backup/
│       └── <timestamp>/
│           └── <catalog>/
│               └── page_NNN.md        # original before repair
└── processed/
    ├── markdown/
    │   └── <catalog>/
    │       └── page_NNN.md            # converted pages
    └── json/
        └── <catalog>/
            ├── card.json              # catalog card
            ├── records.jsonl          # extracted records
            ├── pages.jsonl            # per-page extraction audit
            └── failures.jsonl         # failed LLM chunks
```

`<catalog>` is the source PDF stem everywhere — directory name, the
`catalog` field of cards and records, the `--catalog` filter and the
record id hash. The path rules are implemented in
`aipdf2md.data_layout`.

All output directories (`data/processed/markdown/`, `data/processed/json/`,
`data/interim/`, `logs/` and the per-catalog subdirectories inside them)
are created automatically on the first write — an empty `data/processed/`
or `data/interim/` is a valid starting state.

### File selection per stage

- **`convert`** reads `<catalog>.pdf` from `pdf_parser.input_dir`. Batch
  `--split-pages` writes `<pdf_parser.output_dir>/<catalog>/page_NNN.md`.
  The single-file CLI requires `-i` together with `-o` and writes to that
  explicit output path (or pages directory). The default names
  `<stem>.md`, `<stem>_page_<N>.md` and `<stem>_pages_<S>-<E>.md` under
  `pdf_parser.output_dir` apply to `make_output_path` and direct Python
  calls with `output_file=None`. Later stages consider only immediate
  subdirectories of the Markdown root, so single-file outputs outside a
  catalog directory are ignored.
- **`repair`** enumerates the immediate subdirectories of
  `pdf_parser.output_dir` (or one `<catalog>` with `--catalog`); the
  pages are the `page_NNN.md` files inside, and the source PDF is
  `<pdf_parser.input_dir>/<catalog>.pdf`. Overwritten pages are backed up
  to `<pdf_parser.repair.backup_dir>/<timestamp>/<catalog>/page_NNN.md`.
- **`cards`** enumerates the same Markdown subdirectories under
  `json_extractor.input_dir` and writes
  `<json_extractor.output_dir>/<catalog>/card.json`; an existing card is
  skipped unless `--force` is given.
- **`extract`** enumerates the same catalogs, reads `card.json` (lazily
  building it if missing), processes the table-bearing pages of
  `<json_extractor.input_dir>/<catalog>/` (or only the pages listed in
  `failures.jsonl` with `--retry-failed`) and writes `records.jsonl`,
  `pages.jsonl` and `failures.jsonl` into
  `<json_extractor.output_dir>/<catalog>/`.
- **`validate`** enumerates the same catalogs; per catalog it validates
  `records.jsonl` against the Markdown pages, `failures.jsonl` and
  `pages.jsonl`. Catalogs without `records.jsonl` are reported as
  skipped.

## PDF to Markdown conversion

The conversion processes each page through a quality triage chain and
keeps the first acceptable result:

1. **docling** (no OCR) — fast text-layer extraction.
2. **docling + OCR** — for pages with a missing or broken text layer.
3. **VLM via an OpenAI-compatible provider** — the page is rasterized and
   transcribed by a vision-language model as a last resort.

All conversions — a single page, a page range, a whole document, or a
batch of documents — run through one **LangGraph `StateGraph` pipeline**:
the file queue, the page loop and the triage chain are graph nodes, and
the judge is used only as a *quality judge* (one verdict per candidate
attempt; a structured-output chat LLM by default or Jev, see
[Judge backends](#judge-backends)); the VLM is a separate last-resort
fallback configured by `pdf_parser.vlm.model`. The graph
state is **checkpointed
between nodes** with `SqliteSaver`, so a crashed run resumes from the last
checkpoint (see [Checkpoints & resume](#checkpoints--resume)). Each page
is appended to the output file right after conversion — an interrupted run
never loses finished work (with `--split-pages`, each page is written to
its own Markdown file instead of being appended to a single one). A tqdm
progress bar and status narration
show the pipeline's decisions in real time; every step is also written to
a log file under `logs/`.

```mermaid
flowchart TD
    START --> INIT[init_queue: build file queue]
    INIT -->|files found| LOAD[load_file: inspect_pdf + bounds]
    INIT -->|error / empty| FIN[finalize: report]
    LOAD -->|skip: warning| NEXTF[next_file]
    LOAD -->|ok| PARSE["parse: docling, no OCR"]
    PARSE --> JUDGE{judge: verdict (chat LLM or Jev)}
    JUDGE -->|acceptable| SAVE["save: write page (idempotent) + CSV"]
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

## Architecture

The package is importable: the CLI is a thin wrapper, so every module can be
reused as a building block of a larger multi-agent system.

| Module | Responsibility |
|---|---|
| `aipdf2md.cli` | Thin click group; entry point only, no business logic. Bare `aipdf2md` prints help; every pipeline stage is a subcommand. |
| `aipdf2md.pdf_parser.pipeline` | LangGraph pipeline: `build_pipeline()` (compiled graph, embeddable as a subgraph), `run()` entry point, tqdm progress and status narration. |
| `aipdf2md.pdf_parser.judge` | Quality judge for `convert` and `repair`: verdict models and the `chat` / `jev` judge backends (see "Judge backends"). |
| `aipdf2md.pdf_parser.repair` | Broken-page repair pass: heuristic detection, judge confirm, VLM re-transcription, strict old-vs-new accept (see "Repairing broken pages"). |
| `aipdf2md.pdf_parser.mdtables` | Markdown pipe-table parsing and structural quality heuristics. |
| `aipdf2md.pdf_parser.tools` | LangChain `@tool` functions used by the pipeline; importable for multi-agent systems. |
| `aipdf2md.pdf_parser.prompts` | LLM/VLM/judge prompts of the PDF → Markdown stage, chat and Jev sets side by side (English only). |
| `aipdf2md.json_extractor.cards` | Catalog cards: per-catalog structured context (`aipdf2md cards`), reviewable before extraction. |
| `aipdf2md.json_extractor.pipeline` | LangGraph extraction pipeline (`aipdf2md extract`): parallel per-page LLM extraction (LangChain `batch_as_completed`, bounded concurrency), card backfill, page merges, single-writer idempotent JSONL block writes, checkpointed resume per catalog. |
| `aipdf2md.json_extractor.schema` | Pydantic schemas of the extraction stage (`CatalogCard`, `TableExtraction`, `ToolRecord`). |
| `aipdf2md.json_extractor.normalize` | Deterministic raw-cell → typed-value normalization (decimal commas, ranges, verbatim strings). |
| `aipdf2md.json_extractor.validate` | Output validation (`aipdf2md validate`): schema, cross-record and coverage checks, exit-code gate. |
| `aipdf2md.json_extractor.prompts` | LLM prompts of the extraction stage (English only). |
| `aipdf2md.config` | `config.yaml` and `.env` loading (omegaconf structured config + dotenv). |
| `aipdf2md.data_layout` | Path rules of the `data/` layout shared by all stages: catalog discovery, JSON artifact paths, source PDF path. |
| `aipdf2md.text` | Shared text helpers: symmetric head+tail `truncate_excerpt` for judge and extraction prompts. |
| `aipdf2md.progress` | Shared tqdm queue + item progress bars (`StageBars`) used by the `repair` and `extract` stages; rebuilt from checkpointed state on `--resume`. |
| `aipdf2md.log` | Logging setup and CSV conversion statistics under `logs/`. |

## Checkpoints & resume

The pipeline state (file queue, current file/page, per-page methods) is
checkpointed **between graph nodes** into the SQLite database configured
by `pdf_parser.checkpoint` in `config.yaml` (default
`data/interim/checkpoints.sqlite`; package `langgraph-checkpoint-sqlite`).
Every command line maps to a deterministic **thread id** — think of it as
a save-slot name: repeating the same command targets the same slot
(`--split-pages` included, so split and combined runs never share one).
The id hashes the invocation's input/output/range/mode parameters, not
`--config-path` or the configuration contents; changing only `-c`
therefore reuses the same slot.

- A normal run always starts fresh (existing output is overwritten).
- A crashed or interrupted run (Ctrl+C, `kill -9`, power loss) is resumed
  by repeating **the same command with `--resume`**: the graph continues
  from the last checkpoint instead of starting over. Already finished
  pages are not re-converted (expensive VLM calls are not repeated), and
  page writes are idempotent, so a crash mid-write never duplicates a
  page.
- `--resume` on a finished run prints "already finished" and changes
  nothing.

```sh
uv run aipdf2md convert            # ... interrupted at file 3 of 19, page 7
uv run aipdf2md convert --resume   # continues exactly from file 3, page 7
```

Inspecting stored threads (e.g. for debugging):

```python
from langgraph.checkpoint.sqlite import SqliteSaver

with SqliteSaver.from_conn_string("data/interim/checkpoints.sqlite") as cp:
    print({t.config["configurable"]["thread_id"] for t in cp.list(None)})
```

Note: the checkpoint DB is a single-writer sqlite file — run one
`aipdf2md` process per `pdf_parser.checkpoint` at a time. Old threads accumulate
in the DB; deleting the file (or pointing `pdf_parser.checkpoint` elsewhere)
resets all runs.

## Why LangGraph

- **Crash resume for free** — super-step checkpoints + `--resume` (above).
- **Free tracing** — set `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY`
  and every node/LLM call is traced to
  [LangSmith](https://docs.langchain.com/langsmith/home) (spans, prompts,
  tokens, latency) with zero instrumentation. Off by default; note that
  traces include page content.
- **Time travel** — `graph.get_state_history(config)` lists every
  checkpoint of a run; you can fork from any of them (e.g. re-run a page
  with a different judge model).
- **Live events** — `graph.stream()` yields an event per node: a ready
  data source for external monitors/UIs.
- **Composability** — `build_pipeline()` returns a standard LangChain
  Runnable that embeds as a subgraph into a larger LangGraph multi-agent
  system (inheriting the parent's checkpointer) or wraps into a tool for
  another agent.

### Tools

| Tool | Description |
|---|---|
| `inspect_pdf` | Checks that the PDF exists and returns its page count (pypdfium2). |
| `parse_page_docling` | Parses one page with docling into Markdown, with or without OCR. |
| `vlm_transcribe_page` | Rasterizes a page (pypdfium2) and transcribes it with a VLM via an OpenAI-compatible provider. |
| `make_output_path` | Builds the default output path under `pdf_parser.output_dir`. |
| `make_pages_dir` | Builds the default per-page output directory `<pdf_parser.output_dir>/<stem>` for `--split-pages` batch mode. |
| `make_page_path` | Builds the zero-padded `page_<NNN>.md` file path for one page in `--split-pages` mode. |
| `save_markdown` | Writes or appends Markdown to a file. |

## Judge backends

The quality judge is used in two stages — `convert` and `repair`. Both
support two interchangeable backends selected by
`pdf_parser.judge.backend` in `config.yaml`. The configurations of both
backends stay in the file at the same time; switching is a one-field
change, and `max_chars`, `timeout`, `max_retries` apply to both.

| Backend | How it decides | Verdict payload |
|---|---|---|
| `chat` (default) | An OpenAI-compatible chat model called with structured output (`ChatOpenAI.with_structured_output`); prompts `JUDGE_PROMPT`, `CONFIRM_PROMPT`, `REPAIR_JUDGE_PROMPT` | verdict + free-text `reason` |
| `jev` | The TypeSafe **Jev** decision model through `langchain-typesafe` (`TypeSafeClassifier`, a LangChain `BaseDecisionModel` posting to `<base_url>/v1/systemone`); prompts `JEV_*` in `pdf_parser/prompts.py` | calibrated `noul` probability + diagnostic `choice` |

Jev is a non-generative "decision model": each request sends the page
text as `state` (`{"page": ..., "markdown": ...}`, `{"heuristics": [...],
"markdown": ...}` or `{"old": ..., "new": ...}`) and asks typed
questions — a `Noul` yes/no judgment and a diagnostic `Choice` question
in the same request. The verdict is
`noul >= pdf_parser.judge.jev.threshold` (`threshold` in [0, 1], default
0.5); in every case "yes" means the existing positive verdict of the
stage. The reason is built deterministically, for example:

```text
jev noul=0.04 (< 0.5); defect=missing_content (0.92); model=typesafe/jev-1.16
```

The response's pinned model snapshot (`typesafe/jev-1.16` while the
configured alias is `~typesafe/jev-latest`) is included in the
verdict's deterministic reason and logged with the other verdict fields;
a failed call without a snapshot uses the configured alias instead. The
last decision's probability and threshold of each page are written to
`logs/conversion_stats.csv` (see [Logging](#logging)). Jev requests
authenticate with `OPENAI_API_KEY`;
`pdf_parser.judge.jev.base_url` is the API root that the client appends
`/v1/systemone` to — RouterAI uses `https://routerai.ru/api`
(`provider.base_url` without `/v1`), OpenRouter uses
`https://openrouter.ai/api`. Any judge invocation or response-processing
failure (timeout, HTTP error, malformed response, missing expected
answer ID, or unexpected answer type) is handled like a chat-judge
failure: the verdict is negative, so the calling stage keeps its safe
fallback. Configuration loading happens before this contract applies.

### What the judge decides at each call site

- **`convert` — quality triage** (`judge_quality`, after each candidate
  transcription). The `acceptable` Noul answers "is the Markdown text an
  acceptable conversion of this page?" — coherent, complete, tables
  intact, order codes untruncated, the pipeline length-cut marker not
  treated as a defect — as opposed to a defect: `mojibake` (corrupted
  text layer), `garbled_text`, `collapsed_table`, `missing_content`, or
  `other`. The diagnostic `defect` Choice names which defect was found.
  A probability below the threshold rejects the candidate: `parsing` →
  `ocr` → `vlm`. The chat backend asks the same judgment through
  `JUDGE_PROMPT` and returns `{acceptable, reason}`.
- **`repair` — confirm** (`confirm_broken`, on heuristically flagged
  pages except `manual`, `collapsed_table`, and `sparse_table`). The
  `broken` Noul answers "is the page's table content genuinely unusable?"
  and the diagnostic `reason` Choice says why: `broken_table` (collapsed
  or vanished product table), `truncated_codes`, `toc_scramble`, `other`,
  or `none`. The heuristic signals are hints, not proof; below threshold
  the candidate is a false alarm and is skipped without a VLM call. The
  chat backend uses `CONFIRM_PROMPT` and returns `{broken, reason}`.
- **`repair` — accept** (`judge_repair`, old vs new page). The `better`
  Noul answers "is the VLM re-transcription in `new` structurally
  strictly better than the original in `old`?" — proper tables, complete
  order codes, no lost code or content, glued codes split, empty
  `○/●/√` marker cells filled — and the diagnostic `improvement` Choice
  names the improvement: `tables_better`, `codes_complete`,
  `symbols_filled`, `not_better`, or `other`. Below threshold (or when
  in doubt) the original page is kept. The chat backend uses
  `REPAIR_JUDGE_PROMPT` and returns `{better, reason}`.

The judge is **not** used by `cards`, `extract`, or `validate`:
extraction uses its own `json_extractor.model`. Changing
`pdf_parser.judge.backend` switches the judge for `convert` and `repair`
only.

## Repairing broken pages

Some converted pages come out with broken tables even after the triage
chain: a table collapsed into one cell or one line, order codes
systematically truncated (`TF30314S-` in every row) or missing, or a
product-table page whose table vanished entirely. The `repair`
subcommand finds such pages and re-transcribes them from the source
PDFs with the VLM:

```mermaid
flowchart TD
    START --> INIT[init_queue: catalogs of pages dirs]
    INIT -->|error / empty| FIN[finalize: report]
    INIT --> DETECT[detect: mdtables heuristics]
    DETECT -->|candidate| CONFIRM[confirm: judge verdict]
    DETECT -->|none / --detect-only| NEXTC[next_catalog]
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

**Detection is deterministic** (no judge): every `page_*.md` is parsed
and scored by structural heuristics:

| Heuristic | Signature |
|---|---|
| `collapsed_table` | A single-column table with a huge digit-dense cell — the whole table glued into one cell. |
| `code_dash_rate` | ≥ 50% of the order-code column's values end with a dangling dash (systematic truncation). |
| `code_empty` | Empty cells in the order-code column (identifiers lost in some rows). |
| `shape_outlier` | Rows dramatically shorter than the column's modal code shape (≥ 80% share), e.g. `PM81-31-` among `PM81-31-02040`. |
| `row_width_mismatch` | Rows whose cell count differs from the header. |
| `vanished_table` | No pipe table on a digit-dense page with catalog vocabulary (order-code headers, standards, parameter codes) — the table disappeared during conversion. |
| `toc_scramble` | TOC-like page (a contents heading or several `●`-titles without digits) with column-scramble signatures: two page numbers glued in one cell (`038 084`), page numbers dumped as bare-number lines, or `●`-titles detached from their numbers. Goes through the confirm step. |
| `multi_code_cell` | An order-code cell has at least two whitespace-separated parts with identical shape skeletons (typically glued codes from a merged rowspan group). The parts are compared with one another, not with the column's modal shape. |
| `multi_value_cell` | ≥2 rows contain multi-number cells in the same column (e.g. `0.1 0.05`, `20 22`) — rowspan values that should have been split. |
| `sparse_table` | Table (≥5 rows) with ≥30% empty cells AND at least one fully-empty column — image-glyph markers (○/●/√) that were not transcribed. Skips the confirm step. |

Manual page lists bypass detection and the confirm step (the user is
the confirmation); `toc_scramble`, `multi_code_cell`, and
`multi_value_cell` candidates go through the judge confirm like the
other non-`collapsed_table` triggers; `sparse_table` skips the confirm
step (image glyphs are invisible to text heuristics and to the text
judge alike).

The order-code column is found by header keywords (`артикул`, `код для
заказа`, `код заказа`, `обозначение`, and English counterparts); with
duplicated multi-level headers the matching column with the lowest
empty-cell rate wins.

**Confirm.** Heuristics deliberately over-report, so each candidate is
verified by the judge (`{broken, reason}` — a chat LLM or Jev, see
[Judge backends](#judge-backends)) before any VLM call is spent — except
`collapsed_table`, which is a structural certainty (a single digit-dense
giant cell) and skips confirmation (a judge verdict on a truncated
excerpt only adds false alarms there). For Jev the `broken` probability
must reach `pdf_parser.judge.jev.threshold`. Disable the confirm step
entirely with `pdf_parser.repair.confirm_with_llm: false`.

**Accept.** A confirmed page is re-transcribed with the strengthened
VLM prompt, and a strict judge compares old vs new: the page file is
overwritten **only when the new version is structurally better**
(proper Markdown tables, complete order codes, no lost content). With
Jev the `better` probability must reach `pdf_parser.judge.jev.threshold`.
Overwritten originals are backed up to
`<pdf_parser.repair.backup_dir>/<timestamp>/<catalog>/page_NNN.md`.

The pass is checkpointed into `pdf_parser.checkpoint` (thread ids carry the
`repair-` prefix) and resumes with `--resume`, like the conversion. A
tqdm progress bar (catalogs + candidate pages) and status narration
show the run's decisions live. Start with a dry run — automatic
detection lists the suspects and costs no judge or VLM calls. Combining
`--detect-only` with a manual `--pages` list reports only the candidate
count:

```sh
uv run aipdf2md repair --detect-only        # list suspects, touch nothing
uv run aipdf2md repair                      # confirm + repair everything
uv run aipdf2md repair --catalog tactic-sverla-monolitnye-2026
uv run aipdf2md repair --catalog stratec-gesac-frezernyj-instrument-2025 --pages 3,19
                                            # manual list, skips detect + confirm
uv run aipdf2md repair --resume             # continue an interrupted run
```

## Catalog cards

Extraction needs facts a product page never repeats: the manufacturer,
the marketing series map (series code → tool type, operation, standard,
material, page range), the parameter-units legend, the
workpiece-material conventions. These are summarized once per catalog
into a **catalog card** (`<json_extractor.output_dir>/<catalog>/card.json`),
built from the title, table-of-contents and legend pages with a single
structured-output LLM call (`json_extractor.model`). Cards are a cheap,
human-reviewable quality gate before the expensive extraction run —
open one and fix it by hand if the manufacturer or a series is wrong.

```json
{
  "catalog": "stratec-tactic-metchiki-2026",
  "manufacturer": "TACTIC",
  "year": "2026",
  "domain": "инструмент для нарезания резьбы",
  "series_map": {
    "PM81": {
      "designation": "Метчики для глухих отверстий M2-M10 DIN371 HSSE-Co/ HSSE-PM С покрытием",
      "tool_type": "метчик машинный",
      "operation": "нарезание резьбы в глухих отверстиях",
      "standard": "DIN 371",
      "tool_material": "HSSE-Co/HSSE-PM, с покрытием",
      "pages": "47-48"
    }
  },
  "units_glossary": {"DC": "диаметр резания, мм", "OAL": "общая длина, мм"},
  "material_groups": "P1-P4 — стали <35 HRC; M1-M3 — нержавеющие стали; N — цветные металлы",
  "notes": null,
  "source_pages": [1, 2, 5, 6]
}
```

The card pages are picked deterministically: the first 3 and last 4
pages are always taken, then pages with table-of-contents/legend
markers (heading stems like `обозначени`/`номенклатур` — matched in
headings only, so product tables don't false-match — plus the phrase
`обрабатываемых материалов` anywhere) in ascending order, capped at 12
pages. The manufacturer is normalized to a canonical uppercase register
at build time (a case-insensitive brand map, e.g. `Tactic` → `TACTIC`;
unknown brands pass through as-is with a logged warning). Existing
cards are kept unless `--force` is given; the extraction pipeline
lazily rebuilds missing cards with the same builder. If that lazy build
or save fails, extraction warns and continues with an empty card; the
manufacturer then falls back to a brand inferred from the catalog
directory name or `"unknown"`.

```sh
uv run aipdf2md cards                    # build every missing card
uv run aipdf2md cards --catalog stratec-tactic-metchiki-2026
uv run aipdf2md cards --force            # rebuild all cards from scratch
```

## JSON extraction

The extraction stage turns the converted catalogs into structured
records — normally one record per tooling position, but the source
entity can also be a transposed-table column, a cutting-conditions row
without an order code, or one of several items split from a glued
source cell. Records are written as JSONL to
`<json_extractor.output_dir>/<catalog>/records.jsonl`.
Deterministic code parses the Markdown pipe tables and the page
context; the LLM (`json_extractor.model`) only adds semantics — one
structured-output call per table (chunked into row ranges of
`json_extractor.extract.max_rows_per_call` with the header repeated;
a collapsed table is instead sent as the page's raw text through
`PAGE_FALLBACK_PROMPT`). Header-only tables have no body rows to
extract: they are skipped without an LLM call and recorded explicitly
as `kind: "empty"` in the page audit.

```mermaid
flowchart TD
    START --> INIT[init_queue: catalogs of the Markdown root]
    INIT --> CARD[load_card: card file or lazy build]
    CARD --> PAGES[init_pages: table-bearing pages of the catalog]
    PAGES -->|pages| PROCESS["process_pages: pages in parallel (extract.concurrency)<br/>per page: scan → LLM per table chunk → assemble<br/>main thread writes the page block (idempotent) + audit"]
    PROCESS -->|call failure| FAIL[(failures.jsonl)]
    PAGES -->|no pages| NEXTC[next_catalog]
    PROCESS --> NEXTC
    NEXTC -->|more catalogs| CARD
    NEXTC --> FIN[finalize: report] --> END
```

### Parallel page extraction

Pages of a catalog are independent, and extraction is I/O-bound (the
process idles at ~0.1% CPU while waiting for LLM responses), so pages are
processed in parallel:

- `json_extractor.extract.concurrency` bounds how many table-bearing
  pages are in flight at once (`1` = sequential; the shipped config uses
  `10`). Chunks inside one page stay sequential, so a very long table is
  still one chain of calls; throughput scales across pages.
- Each page is a LangChain `Runnable` executed through
  `Runnable.batch_as_completed` with `max_concurrency` in the run config —
  results arrive in completion order, and every page is a separate
  LangChain run (visible in LangSmith traces when tracing is enabled).
- Workers never write files. The main thread consumes completed pages as
  they arrive and writes each page's block to `records.jsonl`,
  `failures.jsonl` and `pages.jsonl` (`replace_page_lines`, idempotent
  per-page replacement, order-independent), so finished pages are on disk
  immediately. Exactly one writer per JSONL file is guaranteed.
- A chunk-level LLM failure keeps the catch-and-continue policy (failure
  entry in `failures.jsonl`, `--retry-failed` reprocesses the page). An
  unexpected exception escaping a page worker is logged and recorded as a
  page failure entry (`table_index: -1, chunk_index: -1`); the run
  continues and `--retry-failed` picks the page up.
- Checkpoints are written at graph-node boundaries, so the granularity is
  one catalog: a run interrupted mid-catalog re-runs that catalog's pages
  on `--resume` (idempotent block writes prevent duplicates; the cost is
  repeated LLM calls for the pages finished after the last checkpoint).
  The page results written before the interruption stay in the JSONL
  files. Repeat the original command with `--resume`: changing
  `--catalog` or `--limit` selects a different checkpoint thread rather
  than narrowing the interrupted run. For a separately scoped recovery,
  start a fresh run with those options. The checkpoint DB is
  single-writer — run one `extract` process per
  `json_extractor.checkpoint` at a time.
- Because the state schema changed with parallel extraction, checkpoint
  threads created by the older per-page-node graph are not resumable;
  start a fresh `extract` (or delete
  `data/interim/json_extractor.sqlite`) after upgrading.

Each record (`ToolRecord`) carries the order code, provenance
(catalog, page, page file, table index), manufacturer, record kind
(`tool` / `spare_part` / `cutting_conditions`), the series facts
(backfilled from the catalog card — see `filled_from_card`), typed
parameters and extraction warnings. The `series` is validated against
the card and the page text: a model-given series that appears in
neither is dropped with a `warnings` entry (the model occasionally
hallucinates one, e.g. from a column letter).

```json
{
  "id": "9187a04cf23211ac",
  "article": "PM81-31-04070",
  "catalog": "stratec-tactic-metchiki-2026",
  "page": 47,
  "source_page_file": "page_47.md",
  "table_index": 0,
  "manufacturer": "TACTIC",
  "record_kind": "tool",
  "tool_type": "метчик машинный",
  "operation": "нарезание резьбы в глухих отверстиях",
  "series": "PM81",
  "designation": "Метчики для глухих отверстий M2-M10 DIN 371",
  "standard": "DIN 371",
  "tool_material": "HSSE-Co",
  "workpiece_materials": ["P1-P2", "P3-P4", "M1-M3"],
  "parameters": [
    {"name": "Размер", "value": "M4", "unit": null, "raw": "M4"},
    {"name": "Шаг", "value": 0.7, "unit": "mm", "raw": "0.70"},
    {"name": "L", "value": 63, "unit": "mm", "raw": "63"}
  ],
  "compatible_tools": null,
  "cutting_conditions": null,
  "filled_from_card": ["tool_type", "operation", "standard", "tool_material"],
  "warnings": []
}
```

Number values are typed **by code, never by the model** (the LLM copies
cells verbatim into `raw`): a comma is always a decimal separator in
these catalogs (`2,000` → `2.0`), thousands are spaced (`4 000` →
`4000`), numeric ranges become `[lo, hi]` (`10–20` → `[10, 20]`),
anything else stays a verbatim string (`M2-M10`, `12/3`, `●`); units
come from the headers (`Размеры (мм) - A` → name `A`, unit `mm`).
Material-groups tables merge into the `workpiece_materials` of the
page's `tool` records; cutting-conditions tables yield their own typed
records and a short summary string on matching tool records.

Failure policy mirrors the conversion: a failed LLM call never kills
the run — the chunk lands in
`<json_extractor.output_dir>/<catalog>/failures.jsonl`.
`--retry-failed` selects every page present in that file and reprocesses
all chunks on those pages. Every page is also audited in
`<json_extractor.output_dir>/<catalog>/pages.jsonl` (per-chunk table
kinds, explicit `empty` table entries and record counts) for the
coverage cross-check of `aipdf2md validate`. Legacy audit lines with an
empty `tables` list remain accepted for header-only pages. The graph is
checkpointed into `json_extractor.checkpoint` (thread ids carry the
`extract-` prefix). Catalog, limit and retry mode define the thread id;
`config_path` and configuration contents do not. `--resume` repeats the
same command. A tqdm progress bar (catalogs + pages) and status
narration show the run live. Start with a pilot:

```sh
uv run aipdf2md extract --catalog stratec-gesac-razvertki-2025 --limit 5
uv run aipdf2md extract --catalog stratec-tactic-metchiki-2026
uv run aipdf2md extract                      # all catalogs
uv run aipdf2md extract --retry-failed       # reprocess pages containing failed chunks
uv run aipdf2md extract --resume             # continue an interrupted run
```

`--limit` applies only to normal extraction and is ignored with
`--retry-failed`.

## Validating JSONL

`aipdf2md validate` gates the extraction output before any downstream
consumer (a DB loader can simply call it first). The command has no own
config keys: it reads `json_extractor.input_dir` (the Markdown
directories for the coverage re-scan) and `json_extractor.output_dir`
(one JSON directory per catalog). Per catalog it checks
`<json_extractor.output_dir>/<catalog>/records.jsonl`:

- **per line**: parses and validates against the `ToolRecord` schema,
  including the `number | string | [min, max]` parameter domain;
- **per record**: empty `article`s and `tool` records with null
  `tool_type`/`operation`;
- **cross-record**: duplicate `id`s;
- **coverage**: the catalog is re-scanned with `mdtables` and compared
  against the records, `failures.jsonl` and the `pages.jsonl` audit.
  Table-bearing pages with zero records, no failure and no legitimate
  explanation are listed. `toc`, `material_groups`, `other` and `empty`
  are explained no-record kinds. Header-only tables are marked `empty`
  without an LLM call; legacy audit lines with no table-kind entries
  remain accepted.

Hard failures (unparseable line, schema/domain violation, duplicate
id) set a **non-zero exit code**; soft findings are report-only.

```sh
uv run aipdf2md validate                          # all catalogs
uv run aipdf2md validate --catalog stratec-gesac-razvertki-2025
uv run aipdf2md validate && echo "safe to load"   # exit-code gate
```

## Installation

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/):

```sh
git clone <repo-url> && cd AIpdf2md
uv sync
cp .env.example .env   # then put your provider API key into .env
```

OCR uses the engine bundled with docling (RapidOCR by default); no extra
system packages are required on a typical Linux setup.

## Configuration

### `.env` (environment variables)

At the start of every run, `load_env()` loads variables from `./.env`
(the current working directory only — no upward search). **Values from
`.env` overwrite already exported shell variables with the same name**
(python-dotenv `override=True`). For example, with
`export OPENAI_API_KEY=old-key` in the shell and
`OPENAI_API_KEY=new-key` in `.env`, the process ends up using
`new-key`. A missing `.env` is not an error: a warning is logged and the
existing environment is used as-is.

| Variable | Description |
|---|---|
| `OPENAI_API_KEY` | **Required.** API key for the OpenAI-compatible provider selected by `provider.base_url`; also authenticates the Jev judge backend (`pdf_parser.judge.jev`). |
| `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` | Optional proxy settings. |

### `config.yaml`

The configuration is read from `./config.yaml` (current working directory)
or from the path passed with `-c / --config-path`; if neither exists, the
CLI exits with an error — no upward search is performed.

The pipeline talks to **any OpenAI-compatible endpoint**: point
`provider.base_url` at your provider (OpenRouter, vLLM, LM Studio,
DeepSeek, official OpenAI, …) and put its API key into `OPENAI_API_KEY`.
The chat judge backend and the VLM use this endpoint; the Jev judge
backend uses its own `pdf_parser.judge.jev.base_url` (see [Judge
backends](#judge-backends)).

```yaml
# OpenAI-compatible provider shared by all LLM/VLM calls.
# The API key is read from OPENAI_API_KEY (.env), never from this file.
provider:
  base_url: https://routerai.ru/api/v1
  # base_url: https://openrouter.ai/api/v1

pdf_parser:                  # PDF -> Markdown stage: `aipdf2md convert` and
                             # `aipdf2md repair` (repair also consumes this
                             # group's judge/vlm/input_dir/output_dir/checkpoint)
  input_dir: ./data/raw      # source PDFs (batch convert + repair source)
  output_dir: ./data/processed/markdown
                             # converted Markdown (one directory per catalog)
  checkpoint: data/interim/checkpoints.sqlite

  judge:                     # quality judge (conversion triage verdicts and
                             # the repair pass's confirm/accept verdicts)
    backend: chat            # judge backend: `chat` (structured-output LLM
                             # configured below) or `jev` (TypeSafe Jev
                             # decision model configured in `judge.jev`);
                             # applies to both convert and repair
    model: google/gemini-3.5-flash-lite
                             # chat backend only: LLM model for the
                             # structured verdicts; ignored when backend
                             # is `jev`
    temperature: 0.0         # chat backend only: sampling temperature
    max_chars: 10000         # source-text budget for texts sent to the judge;
                             # the omission marker is added on top; 0 disables
                             # truncation (both backends)
    max_tokens: 1024         # chat backend only: hard cap on the verdict
                             # generation
    timeout: 120             # per-request timeout, seconds (both backends)
    max_retries: 0           # client-side retries (0 = fail fast; both)
    jev:                     # jev backend only: TypeSafe Jev decision model
                             # answering typed questions about the page text
                             # with a probability instead of generated text;
                             # authenticates with OPENAI_API_KEY
      model: "~typesafe/jev-latest"
                             # Jev model alias: follows the current Jev
                             # release on RouterAI; the response's pinned
                             # snapshot (e.g. `typesafe/jev-1.16`) is logged
                             # and written to the stats CSV instead
      base_url: https://routerai.ru/api
                             # TypeSafe API root; the client posts to
                             # `<base_url>/v1/systemone` (= provider.base_url
                             # without the `/v1` suffix; OpenRouter:
                             # https://openrouter.ai/api)
      threshold: 0.5         # verdict cut-off: noul >= threshold means "yes"
                             # (acceptable / broken / better), below means
                             # "no"; range [0, 1]

  vlm:                       # vision model, last-resort page transcription
    model: qwen/qwen3-vl-235b-a22b-instruct
    temperature: 0.0
    max_tokens: 16384        # client-side cap on output tokens
    dpi: 200                 # rasterization resolution for page images
    retries: 3               # total attempts per page (1 = no retries)

  ocr:
    dpi: 300                 # rasterization resolution used by docling OCR

  repair:                    # the broken-page repair pass
    backup_dir: data/interim/repair_backup
    confirm_with_llm: true   # judge-confirms heuristic candidates before
                             # spending VLM calls on them
    heuristics:              # suspicion thresholds of the repair detector
      collapsed_min_cell_len: 500
      min_digit_density: 0.05
      code_dash_rate_min: 0.5
      page_keyword_hits_min: 2
      toc_bullet_lines_min: 3
      scramble_multi_number_cells_min: 2
      scramble_bare_number_lines_min: 3
      multi_value_rows_min: 2
      sparse_empty_rate: 0.3

json_extractor:              # Markdown -> JSON stage: `aipdf2md cards`,
                             # `aipdf2md extract`, `aipdf2md validate`
  input_dir: ./data/processed/markdown
  output_dir: ./data/processed/json
                             # per-catalog JSON artifacts
  checkpoint: data/interim/json_extractor.sqlite

  model: qwen/qwen3-235b-a22b-2507
  temperature: 0.0
  max_tokens: 32768          # cap on a single card/table response
  timeout: 120               # per-request timeout, seconds
  max_retries: 0             # client-side retries (0 = fail fast; pages with
                             # failed chunks are reprocessed by --retry-failed)

  cards:                     # catalog-card building (aipdf2md cards)
    max_context_chars: 60000 # approximate source-text budget for the card
                             # prompt; each picked page keeps at least 200
                             # chars, with separators and omission markers
                             # added on top

  extract:                   # per-table extraction (aipdf2md extract)
    max_rows_per_call: 60    # long tables are extracted in row ranges
    max_context_chars: 24000 # source-text budget for page context and for the
                             # full raw page in collapsed-table fallback;
                             # omission markers are added on top
    concurrency: 10          # table-bearing pages extracted in parallel
                             # (1 = sequential); one writer thread updates
                             # the JSONL files

logging:
  level: INFO                # log level for the log file
  dir: logs                  # directory for timestamped log files
  max_bytes: 10485760        # log file rotation threshold, bytes (10 MiB)
  backup_count: 5            # number of rotated log files to keep
```

The keys are validated against a schema when the file is loaded: an
unknown key (e.g. a typo) fails at startup, `pdf_parser.judge.backend`
must be `chat` or `jev`, `pdf_parser.judge.jev.threshold` must be in
[0, 1], and the three keys without defaults — `pdf_parser.judge.model`
(required only with `backend: chat`), `pdf_parser.vlm.model`, and
`json_extractor.model` — are reported as missing. Every other key may be
omitted and falls back to the schema default in `config.py`, which
mostly matches the values shown above; note that `provider.base_url`
defaults to `https://openrouter.ai/api/v1`, and
`json_extractor.extract.max_context_chars` /
`json_extractor.extract.concurrency` default to `12000` / `1`
respectively — the shipped `config.yaml` overrides these three fields.

**A note on VLM empty responses.** Reasoning-style models may spend the
whole `max_tokens` budget on hidden reasoning and return *empty* content;
providers can also return empty responses on cold starts or mid-stream
failures (see, for example, the [OpenRouter error docs](https://openrouter.ai/docs/api_reference/errors-and-debugging)).
The pipeline retries an empty VLM response (`pdf_parser.vlm.retries` attempts in
total) and then marks the page
`failed` (an `*ERROR: ...*` placeholder is written, the run continues).
Each VLM call logs its `finish_reason` — if you see empty responses with
`finish_reason=length`, increase `pdf_parser.vlm.max_tokens` or switch `pdf_parser.vlm.model`
to a non-reasoning vision model. A page that fails every method appears
in the single-file report's "Failed pages" list and can be re-converted
later with a single-file run over just those pages. Batch reports
contain only per-file outcomes; consult the log and CSV statistics for
page details.

**A note on truncated VLM responses.** If a response is cut off at the
output token limit (`finish_reason=length`), the truncated Markdown is
kept as-is — the page is *not* marked failed — but a `WARNING:` is
printed to the console and written to the log, so treat such pages as
incomplete. If the configured `pdf_parser.vlm.max_tokens` is too small for a page,
raise it (or set it to `null` so the model's own output limit applies) or
switch `pdf_parser.vlm.model` to a vision model with a larger output limit, then
re-run the affected files.

### Logging

Every run creates a timestamped log file under `logs/`
(e.g. `logs/2026_12_13T01_30_00-aipdf2md.log`, rotated at
`logging.max_bytes` × `logging.backup_count` backups — 10 MiB × 5 by
default). It records every tool call, every judge verdict (chat LLM or
Jev) and VLM request, and the final report. Set `logging.level: DEBUG` in
`config.yaml` to also capture full judge prompts/requests and converted
page texts. The console shows only the tqdm progress bar, status
narration, and warnings.

In addition, every recognized page appends one row to the cumulative
statistics file `logs/conversion_stats.csv`:

| Column | Content |
|---|---|
| `file` | Name of the processed PDF file. |
| `judge_backend` | Active judge backend (`pdf_parser.judge.backend`): `chat` or `jev`. |
| `judge_model` | Model associated with the verdict: `pdf_parser.judge.model` for `chat`; for `jev`, the pinned response snapshot after a successful call or the configured alias after a failed call. |
| `vlm_model` | VLM from `config.yaml` (`pdf_parser.vlm.model`). |
| `page` | Absolute 1-based page number. |
| `method` | Method the page finished with: `parsing` (docling), `ocr` (docling+OCR), `vlm`, or `failed` (no method produced an acceptable result). |
| `judge_probability` | Jev `noul` probability of the last judge call for the page — the decision that led to the final method; for `vlm` and `failed` this is the rejected OCR verdict, because VLM output is not judged. Empty for `chat` and for failed judge calls. |
| `judge_threshold` | Jev threshold (`pdf_parser.judge.jev.threshold`) used for that decision. Empty for `chat`. |
| `finished_at` | Page completion timestamp, same format as the log (`2026-12-13 01:34:53,181`). |

If an existing `conversion_stats.csv` was written with an older column
set (for example the former `llm_model` column before the Jev judge was
added), it is archived next to it as
`conversion_stats.legacy-<timestamp>.csv` and a fresh file with the
current header is started, so old rows are kept separate and never mixed
under the new header.

Example row (`jev` backend):

```csv
stratec-gesac-razvertki-2025.pdf,jev,typesafe/jev-1.16,qwen/qwen3-vl-235b-a22b-instruct,7,vlm,0.04,0.5,"2026-12-25 01:34:53,181"
```

## Usage

Every user scenario (all commands run from the project root). The CLI is a
group of subcommands, one per pipeline stage; **bare `aipdf2md` no longer
converts anything** — it prints the help (use `aipdf2md convert` where
plain `aipdf2md` was used before).

| Scenario | Command |
|---|---|
| Batch: every PDF in `pdf_parser.input_dir` | `uv run aipdf2md convert` |
| **Resume** batch after a crash | `uv run aipdf2md convert --resume` |
| Single file (`-o` required with `-i`) | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog.md` |
| Single file, page range | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/pages.md -s 3 -e 5` |
| Single page (range of one) | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/page5.md -s 5 -e 5` |
| From page 10 to the end | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/tail.md -s 10` |
| First 10 pages | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/head.md -e 10` |
| Resume a single-file run | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog.md --resume` |
| Single file, one Markdown file per page | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog --split-pages` |
| Batch: one Markdown file per page | `uv run aipdf2md convert --split-pages` |
| Resume a split run | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog --split-pages --resume` |
| Alternative config file | `uv run aipdf2md convert -c configs/experiment.yaml` |
| LangSmith tracing | `LANGSMITH_TRACING=true LANGSMITH_API_KEY=... uv run aipdf2md convert` |

Batch mode details: results go to `pdf_parser.output_dir`; up to two
progress bars are shown (the file queue when more than one PDF is
queued, plus pages of the current file); files failing inspection are
skipped with a warning. `--start`/`--end` are 1-based and inclusive; each
may be used independently. Without `-i`, the `-o`, `-s` and `-e` options
are ignored (a warning is printed); `--split-pages` applies to every file
in the queue.

Default output naming in `pdf_parser.output_dir`:

- whole document → `<name>.md`
- page range → `<name>_pages_<S>-<E>.md`
- single page → `<name>_page_<N>.md`

With `--split-pages`, each converted page is written to its own file
instead: `-o` names the pages directory in single-file mode (e.g.
`out/catalog/page_005.md`), and batch mode uses
`<pdf_parser.output_dir>/<name>/page_<NNN>.md` (one directory per
catalog, named like the PDF stem). Page numbers are
absolute (page 50 of the document is always `page_050.md`) and zero-padded
to the width of the document's page count, so the files sort naturally.
Each page file starts with the same `## Page N` heading as the combined
output. Fresh runs never delete existing page files: pages of the
converted range are overwritten, files outside the range are left
untouched.

Each page is appended to the output file right after conversion, so an
interrupted run keeps all finished pages. A tqdm progress bar and status
narration (in English) show the triage decisions live. A single-file
final report lists the output path and conversion method per page
(docling, docling+OCR, VLM, or VLM (failed)); a batch report contains
only the per-file outcomes.

## Repository layout

```
AIpdf2md/
├── src/aipdf2md/       # the package: cli (group), config, data_layout,
│   │                   # log, progress, text
│   ├── pdf_parser/     # the PDF → Markdown stage: pipeline, judge, repair,
│   │                   # mdtables, tools, prompts
│   └── json_extractor/ # the Markdown → JSON stage: pipeline, cards,
│                       # schema, normalize, validate, prompts
├── data/               # see "Data layout" (gitignored)
│   ├── raw/            # source PDFs
│   ├── interim/        # checkpoints sqlite dbs, repair backups
│   └── processed/
│       ├── markdown/   # converted catalogs (<catalog>/page_NNN.md)
│       └── json/       # extraction artifacts (<catalog>/*)
├── notebooks/          # Jupyter experiments
├── logs/               # run logs (gitignored)
├── config.yaml         # provider / paths / judge / VLM / OCR / logging
├── .env                # secrets (gitignored), see .env.example
├── pyproject.toml      # project metadata and dependencies (uv)
├── requirements.txt    # pip-compatible export of the lockfile (uv export)
└── ruff.toml           # lint + format configuration
```
