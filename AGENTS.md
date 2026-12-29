# AGENTS.md

An LLM-powered data-preparation workflow for technical tooling catalogs:
PDF → Markdown conversion, repair of pages with broken tables, and
extraction of structured tooling records (JSONL) destined for a database.
The Markdown is later used to build a RAG system; the database and the RAG
will feed a technologist's assistant agent. There are no tests and no CI yet.

## Architecture

- `src/aipdf2md/cli.py` — CLI entry point (click group). Must stay THIN:
  interface only, no business logic — implementation always lives in separate
  modules. This keeps the workflow usable both as a standalone utility and as
  importable modules inside larger multi-agent systems. Bare `aipdf2md`
  prints help; every pipeline stage is an explicit subcommand (`convert`, …).
- `src/aipdf2md/pdf_parser/` — the PDF → Markdown stage package:
  - `pipeline.py` — conversion workflow orchestration: a LangGraph
    `StateGraph` (file queue, quality triage, judge verdicts via
    `judge.py`) checkpointed with `SqliteSaver` (DB path from
    `pdf_parser.checkpoint` in `config.yaml`, default
    `data/interim/checkpoints.sqlite`), resumable via `--resume`; tqdm
    progress and status narration.
  - `judge.py` — the quality judge shared by `convert` and `repair`:
    verdict models (`QualityAssessment`, `BrokenVerdict`, `AcceptVerdict`)
    and two backends selected by `pdf_parser.judge.backend` — `chat`
    (structured-output `ChatOpenAI`) and `jev` (TypeSafe Jev decision
    model via `langchain-typesafe`, `noul` probability vs
    `judge.jev.threshold`, diagnostic `choice`).
  - `repair.py` — broken-page repair pass (`aipdf2md repair`): heuristic
    detection, optional judge confirm, VLM re-transcription, strict
    old-vs-new accept, backups under `pdf_parser.repair.backup_dir`.
  - `mdtables.py` — Markdown pipe-table parsing and structural quality
    heuristics (used by `repair.py` and by the JSON extraction stage).
  - `tools.py` — pipeline tools (LangChain `@tool` functions).
  - `prompts.py` — the stage's LLM/VLM prompts and the Jev judge prompts
    (chat and Jev sets side by side, English only).
- `src/aipdf2md/json_extractor/` — the Markdown → JSON extraction stage package:
  - `pipeline.py` — extraction workflow (`aipdf2md extract`): LangGraph
    `StateGraph` (per-page LangChain `Runnable` batch with bounded
    concurrency via `Runnable.batch_as_completed` /
    `extract.concurrency`, per-table-chunk LLM calls sequential inside a
    page, card backfill, page merges, single-writer idempotent JSONL
    block writes) checkpointed with `SqliteSaver` into
    `json_extractor.checkpoint` (default
    `data/interim/json_extractor.sqlite`), resumable via `--resume`
    (checkpoint granularity: one catalog).
  - `cards.py` — catalog cards (`aipdf2md cards`): per-catalog structured
    context (manufacturer, series map, units legend), written to
    `<json_extractor.output_dir>/<catalog>/card.json`.
  - `schema.py` — pydantic schemas (`CatalogCard`, `TableExtraction`,
    `ToolRecord`).
  - `normalize.py` — deterministic raw-cell → typed-value normalization.
  - `validate.py` — output validation (`aipdf2md validate`): schema,
    cross-record and coverage checks, exit-code gate for DB loads.
  - `prompts.py` — the stage's LLM prompts (English only).
- `src/aipdf2md/config.py` — `config.yaml` loading (omegaconf, dataclass schema validation).
- `src/aipdf2md/data_layout.py` — path rules of the `data/` layout shared
  by all stages: catalog discovery (immediate subdirectories of the
  Markdown root), JSON artifact paths (`<json_dir>/<catalog>/card.json`,
  `records.jsonl`, `pages.jsonl`, `failures.jsonl`) and the source PDF
  path. A catalog id is the source PDF stem everywhere.
- `src/aipdf2md/log.py` — logging setup (module `logging`, files under `logs/`)
  and per-page CSV statistics (`logs/conversion_stats.csv`, including the
  judge backend/model and Jev probability/threshold; legacy headers are
  archived on append).
- `src/aipdf2md/text.py` — shared text helpers (`truncate_excerpt`).
- `src/aipdf2md/progress.py` — shared tqdm queue+page progress bars
  (`StageBars`) used by the repair/extract stages; bars are
  transient and rebuilt from checkpointed state on `--resume`.
- `.env` is loaded at startup with `override=True` (existing env vars are overwritten).
- pypdf may be added ONLY if a needed operation is unsupported by docling/pypdfium2;
  such additions must be explicitly reported.

## Conventions

- The user may write in any language, but agents must ALWAYS think/reason in English.
- When writing code that touches LLMs, tools or orchestration, ALWAYS
  consult the current LangChain/LangGraph documentation first
  (`docs-langchain` and `reference-langchain` MCP servers; Context7 for
  other libraries) and use LangChain-native tools and abstractions
  (`@tool`, structured output, `Runnable.bind`/`batch_as_completed`,
  checkpointers, etc.) to the maximum extent instead of hand-rolling
  equivalents. Pinned deps (`langchain-openai>=1.8`, `langgraph>=1.3`,
  `langchain-typesafe>=0.1`) are newer than model training data.
- Every data manipulation is a separate named function (within reason);
  graph nodes stay thin and may call several such functions in a row.
- Tests and pilot runs always run on a couple of pilot documents;
  processing of ALL catalogs (full cards/repair/extract batches) is
  started by the user only.
- Docstrings use NumPy style (also enforced by ruff `D` rules).
- Commits are authored as `git config --local user` when set, otherwise
  `git config --global user`. If neither is set, report it and ask the user
  what to do — never choose the commit author yourself.
- This is a standalone project. Documentation, docstrings and comments must
  NOT reference other projects. Allowed references: libraries and their
  documentation, and publications (web, arXiv).

## Documentation

- Docstrings and all Markdown documentation are always written in English.
- The root `README.md` is the entry point: current capabilities, a working
  Quickstart, CLI summary and links to the documentation. It must not become
  a duplicate of the detailed reference documents.
- `docs/README.md` is the documentation index. Topic ownership is fixed:
  `usage.md` for pipeline commands, `configuration.md` for settings,
  `data-formats.md` for artifacts and schemas, `operations.md` for runtime
  behavior/recovery/troubleshooting, `architecture.md` for implementation
  details and `development.md` for contributor workflows.
- Keep one canonical section per topic. Other documents summarize it only
  when needed and link to the canonical section instead of copying it.
- Write for progressive disclosure: user tasks before implementation
  details, one main idea per paragraph, neutral language and copy-safe
  commands. Keep migration notes and internal API details out of the first
  run path.
- After ANY change to code or configuration files, ALWAYS update the
  corresponding docstrings and every affected canonical document in the
  same change. Update the root README only when its summary, Quickstart or
  navigation is affected. Documentation must never drift from the project.
- When moving or renaming a section, update every incoming link and the
  documentation index in the same change. Do not leave compatibility text
  pointing at removed README anchors.
- All local documentation links must be relative, case-correct and point to
  existing files. Every Markdown document linked from the root README must
  exist in the repository; non-Markdown targets such as `config.yaml` and
  `LICENSE.txt` must resolve as well. Use `docs/<file>.md` from the root,
  `./<file>.md` between documents in `docs/`, and `../<file>` for root files.
- After EVERY documentation restructuring or link edit, check all local
  Markdown link targets and GitHub-style anchors. A file existing is not
  enough when the link includes an anchor: the target heading must exist.
- Validate executable examples proportionally to the change: compare YAML
  with `config.yaml`, parse JSON examples and validate schema-backed
  examples, and compare command/options tables with CLI help. Do not run a
  full catalog batch merely to check documentation.

## Toolchain

- Python 3.12, managed with **uv** (`uv.lock` committed, `.venv/` at root).
  - Setup: `uv sync` · Run anything: `uv run <cmd>` · Add deps: `uv add <pkg>` / `uv add --dev <pkg>`
- Code style: PEP8, enforced by **ruff** (lint + autoformat config in `./ruff.toml`, not pyproject).
  - Non-defaults: line length 80, `D` docstring rules enforced, `*.ipynb` is linted too.
  - After EVERY code change, you MUST autoformat the changed files, always in this order:

    ```sh
    uv run ruff format
    uv run ruff check --fix
    ```
- No typechecker or test framework configured.

## Stack

- **docling** + **pypdfium2** for PDF parsing/conversion — prefer these over adding new PDF libraries.
- **LangChain** with `langchain-openai` for LLM/VLM calls — any
  OpenAI-compatible provider via `provider.base_url` in `config.yaml`; the API key
  is read from `OPENAI_API_KEY`.
- **LangChain decision models** with `langchain-typesafe` (`TypeSafeClassifier`,
  `Noul`/`Choice`/`NoulCriteria`) for the optional Jev judge backend
  (`pdf_parser.judge.backend: jev`); Jev uses `judge.jev.base_url`
  (RouterAI `https://routerai.ru/api`, POSTs to `/v1/systemone`) and the
  same `OPENAI_API_KEY`. Switching `judge.backend` between `chat` and
  `jev` switches the prompt set in `pdf_parser/prompts.py` as well.
- LangChain/LangGraph docs: query the `docs-langchain` and `reference-langchain` MCP servers instead of relying on prior knowledge — pinned deps (`langchain-openai>=1.8`, `langgraph>=1.3`, `langchain-typesafe>=0.1`) are newer than model training data. For docling, use context7 (`/docling-project/docling`).
- Root `config.yaml` selects provider/model; it is loaded and validated against
  the dataclass schema by `config.py` at startup.

## Environment

- `.env` provides `OPENAI_API_KEY` and HTTP(S)/ALL proxy vars. The proxy breaks `uvx`-launched processes — `.opencode/opencode.jsonc` wraps the arxiv MCP server in `env -u ALL_PROXY -u all_proxy` for this reason. If a spawned tool fails on network, suspect the proxy first. Remote MCP servers (HTTPS) work through the proxy fine; only local `uvx` processes needed `ALL_PROXY` stripped.

## Layout

- `data/` — data processed by the workflow (gitignored `*`): `data/raw/` — source PDFs (Russian STRATEC tooling catalogs), `data/interim/` — checkpoints (`checkpoints.sqlite`, `json_extractor.sqlite`) and `repair_backup/<timestamp>/<catalog>/` backups, `data/processed/markdown/<catalog>/page_NNN.md` — converted pages, `data/processed/json/<catalog>/` — `card.json`, `records.jsonl`, `pages.jsonl`, `failures.jsonl`. `logs/` is also gitignored. See `docs/data-formats.md`.
- `docs/` — user, operations, data-format, architecture and development
  documentation; `docs/README.md` is the index.
- Source PDFs can have very complex layouts (tables, images) and corrupted text layers — don't assume plain text extraction works.
- `tmp/` — temporary files and drafts that will NEVER be added to the repo. Do NOT inspect its contents or make notes about files from it unless the user explicitly asks.
- `notebooks/` — for Jupyter experiments (jupyterlab is a dev dependency).
