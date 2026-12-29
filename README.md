# AIpdf2md

AIpdf2md prepares technical tooling catalogs for databases and RAG systems.
It converts complex PDF pages into Markdown, repairs broken tables and
extracts typed tooling records as JSONL. It is designed for documents with
tables, images and potentially corrupted text layers, such as STRATEC
GESAC and TACTIC catalogs.

The implemented pipeline produces two primary data products:

- per-page Markdown for subsequent RAG indexing;
- validated, per-catalog JSONL records for a relational or NoSQL database.

## Pipeline

```mermaid
flowchart LR
    PDF[PDF catalogs] --> CONVERT[convert: PDF to Markdown]
    CONVERT --> REPAIR[repair: optional broken-page repair]
    REPAIR --> CARDS[cards: catalog context]
    CARDS --> EXTRACT[extract: Markdown to JSONL]
    EXTRACT --> VALIDATE[validate: output gate]
```

| Command | Purpose |
|---|---|
| `convert` | Extract pages with docling, OCR and a VLM fallback |
| `repair` | Detect broken pages and replace them only after a better VLM re-transcription |
| `cards` | Build reviewable manufacturer, series and units context |
| `extract` | Create typed tooling records, audit entries and failure logs |
| `validate` | Check schemas, record consistency and extraction coverage |

## Quickstart

This example processes one catalog. It does not start a full batch over
`data/raw/`.

### 1. Install

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/):

```sh
cd AIpdf2md
uv sync
cp .env.example .env
uv run aipdf2md --help
```

Put the provider API key in `.env`. OCR uses docling's bundled RapidOCR
engine; a typical Linux installation needs no additional OCR system
packages.

### 2. Check the provider configuration

The shipped [`config.yaml`](config.yaml) selects RouterAI and its configured
model IDs. Change the endpoint or models when using another provider. The
endpoint must support the required structured-output and vision
capabilities, not only an OpenAI-compatible HTTP route.

See [Provider requirements](docs/configuration.md#provider-requirements)
and [Minimal configuration](docs/configuration.md#minimal-configuration).

### 3. Convert one catalog into per-page Markdown

Place the source at `data/raw/<catalog>.pdf`, then set `CATALOG` to its file
stem. For example, `data/raw/catalog.pdf` uses `CATALOG=catalog`:

```sh
CATALOG=catalog
uv run aipdf2md convert \
  -i "data/raw/${CATALOG}.pdf" \
  -o "data/processed/markdown/${CATALOG}" \
  --split-pages
```

`--split-pages` is required for the downstream pipeline: later stages
recognize `<catalog>/page_NNN.md` directories, not combined `.md` files in
the Markdown root.

### 4. Optionally inspect and repair broken pages

Detection-only performs no judge or VLM calls and modifies no pages:

```sh
uv run aipdf2md repair --catalog "$CATALOG" --detect-only
```

Review the report. To run the confirm/repair/accept flow:

```sh
uv run aipdf2md repair --catalog "$CATALOG"
```

Overwritten originals are backed up. See [Repair](docs/usage.md#repair).

### 5. Build and review the catalog card

```sh
uv run aipdf2md cards --catalog "$CATALOG"
```

Review `data/processed/json/${CATALOG}/card.json` before a large extraction
run and correct it manually if necessary. See
[Catalog cards](docs/data-formats.md#catalog-cards).

### 6. Extract and validate

```sh
uv run aipdf2md extract --catalog "$CATALOG"
uv run aipdf2md validate --catalog "$CATALOG"
```

The main result is
`data/processed/json/${CATALOG}/records.jsonl`. Validation schema/domain
errors and duplicate IDs produce a non-zero exit code; coverage findings
are report-only.

For a pilot extraction, add `--limit 5`. Unprocessed table-bearing pages
then remain a soft coverage finding until the full selected catalog is
extracted. See [Extract](docs/usage.md#extract) and
[Validate](docs/usage.md#validate).

## CLI at a glance

Run all commands from the project root. Bare `aipdf2md` prints help.

| Scenario | Command |
|---|---|
| Batch conversion for downstream stages | `uv run aipdf2md convert --split-pages` |
| Resume the identical command | Add `--resume` |
| Detect repair candidates without model calls | `uv run aipdf2md repair --detect-only` |
| Build missing catalog cards | `uv run aipdf2md cards` |
| Pilot one catalog | `uv run aipdf2md extract --catalog catalog --limit 5` |
| Retry pages with failed extraction chunks | `uv run aipdf2md extract --retry-failed` |
| Gate a database load | `uv run aipdf2md validate && echo "safe to load"` |

Full command tables and option behavior are in
[Pipeline usage](docs/usage.md).

## Output artifacts

Each extracted catalog has this JSON directory:

```text
data/processed/json/<catalog>/
├── card.json
├── records.jsonl
├── pages.jsonl
└── failures.jsonl
```

- `card.json` contains catalog-level context.
- `records.jsonl` contains typed `ToolRecord` objects.
- `pages.jsonl` contains per-page extraction audit, including explicit
  `empty` table entries.
- `failures.jsonl` contains chunk or page-worker failures for retry.

Schemas and examples are in [Data formats](docs/data-formats.md).

## Documentation

| Document | Use it for |
|---|---|
| [Documentation index](docs/README.md) | Reading paths and topic ownership |
| [Pipeline usage](docs/usage.md) | All commands, options and stage behavior |
| [Configuration](docs/configuration.md) | Environment, providers, models and every config key |
| [Data formats](docs/data-formats.md) | Directory contracts and JSON/JSONL examples |
| [Operations](docs/operations.md) | Resume, retries, concurrency, logs and troubleshooting |
| [Architecture](docs/architecture.md) | Modules, graphs, judge internals and integration APIs |
| [Development](docs/development.md) | Repository workflow, Ruff, pilot checks and doc maintenance |

Common operational tasks:

- [Checkpoints and resume](docs/operations.md#checkpoints-and-resume)
- [Failures and retries](docs/operations.md#failures-and-retries)
- [Troubleshooting](docs/operations.md#troubleshooting)
- [Logging and tracing](docs/operations.md#logging-and-tracing)

## Development and license

Contributor setup and documentation checks are in
[Development](docs/development.md). AIpdf2md is distributed under the
[MIT License](LICENSE.txt).
