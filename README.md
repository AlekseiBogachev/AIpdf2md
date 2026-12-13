# AIpdf2md

An AI agent that converts PDF documents into clean Markdown files for
subsequent use in RAG systems. It is designed for technical documents with
complex layouts (tables, images) and possibly corrupted text layers, such as
the STRATEC tooling catalogs.

The agent processes each page through a quality triage chain and keeps the
first acceptable result:

1. **docling** (no OCR) — fast text-layer extraction.
2. **docling + OCR** — for pages with a missing or broken text layer.
3. **VLM via OpenRouter** — the page is rasterized and transcribed by a
   vision-language model as a last resort.

## Architecture

The package is importable: the CLI is a thin wrapper, so every module can be
reused as a building block of a larger multi-agent system.

All conversions — a single page, a page range, a whole document, or a
batch of documents — run through one deterministic Python pipeline: the
file queue and page loop, the triage chain, result assembly and saving are
code, not an LLM dialog. The LLM is used only
as a *quality judge* (a single structured-output call per attempt) and as
the VLM fallback. This keeps long documents reliable: no growing agent
context, no graph step limits. Each page is appended to the output file
immediately, so an interrupted run never loses finished work. A tqdm
progress bar and expert status narration show the pipeline's decisions in
real time; every step is also written to a log file under `logs/`.

```mermaid
flowchart TD
    A["PDF path, optional --start / --end"] --> B{inspect_pdf}
    B -->|missing / 0 pages / bad range| ERR[Report error and stop]
    B -->|valid| LOOP["tqdm loop: for page start..end"]
    LOOP --> T1["parse_page_docling (no OCR)"]
    T1 --> J1{LLM judge}
    J1 -->|acceptable| SAVE["Append page to output file"]
    J1 -->|unacceptable| T2["parse_page_docling (OCR)"]
    T2 --> J2{LLM judge}
    J2 -->|acceptable| SAVE
    J2 -->|unacceptable| T3[vlm_transcribe_page]
    T3 --> SAVE
    SAVE --> MORE{More pages?}
    MORE -->|yes| LOOP
    MORE -->|no| REP[Report path + method per page]
```

| Module | Responsibility |
|---|---|
| `aipdf2md.cli` | Thin click CLI; entry point only, no business logic. |
| `aipdf2md.agent` | Orchestration: `run()` entry point, deterministic `convert_document` / `convert_page` pipeline, LLM quality judge, tqdm progress and status narration. |
| `aipdf2md.tools` | LangChain `@tool` functions used by the pipeline; importable for multi-agent systems. |
| `aipdf2md.prompts` | All LLM/VLM/judge prompts (English only). |
| `aipdf2md.config` | `config.yaml` and `.env` loading (omegaconf + dotenv). |
| `aipdf2md.log` | Logging setup: timestamped rotating log files under `logs/`. |

### Tools

| Tool | Description |
|---|---|
| `inspect_pdf` | Checks that the PDF exists and returns its page count (pypdfium2). |
| `parse_page_docling` | Parses one page with docling into Markdown, with or without OCR. |
| `vlm_transcribe_page` | Rasterizes a page (pypdfium2) and transcribes it with a VLM via OpenRouter. |
| `make_output_path` | Builds the default output path under `data/processed/`. |
| `save_markdown` | Writes or appends Markdown to a file. |

## Installation

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/):

```sh
git clone <repo-url> && cd AIpdf2md
uv sync
cp .env.example .env   # then put your OpenRouter key into .env
```

OCR uses the engine bundled with docling (RapidOCR by default); no extra
system packages are required on a typical Linux setup.

## Configuration

### `.env` (environment variables)

At the start of every run, `load_env()` loads variables from `./.env`
(the current working directory only — no upward search). **Values from
`.env` overwrite already exported shell variables with the same name**
(python-dotenv `override=True`). For example, with
`export OPENROUTER_API_KEY=old-key` in the shell and
`OPENROUTER_API_KEY=new-key` in `.env`, the process ends up using
`new-key`. A missing `.env` is not an error: a warning is logged and the
existing environment is used as-is.

| Variable | Description |
|---|---|
| `OPENROUTER_API_KEY` | **Required.** API key for OpenRouter. |
| `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` | Optional proxy settings. |

### `config.yaml`

The configuration is read from `./config.yaml` (current working directory)
or from the path passed with `-c / --config-path`; if neither exists, the
CLI exits with an error — no upward search is performed.

```yaml
provider_name: openrouter
base_url: https://openrouter.ai/api/v1

raw_data_dir: ./data/raw           # input PDFs for batch mode
processed_data_dir: ./data/processed  # default output directory

agent:                 # the LLM that drives the triage workflow
  model: google/gemma-4-31b-it
  temperature: 0.0

vlm:                   # the vision model used for the last-resort fallback
  model: google/gemma-4-31b-it
  temperature: 0.0
  max_tokens: 4096
  dpi: 200             # rasterization resolution for page images sent to the VLM

ocr:
  dpi: 300             # rasterization resolution used by docling OCR

judge:
  max_chars: 8000      # truncation limit for texts sent to the quality
                       # judge; 0 disables truncation

logging:
  level: INFO          # log level for the log file
  dir: logs            # directory for timestamped log files
```

### Logging

Every run creates a timestamped log file under `logs/`
(e.g. `logs/2026_12_13T01_30_00-aipdf2md.log`, rotated at 10 MB × 5
backups). It records every tool call, every LLM judge verdict and VLM
request, and the final report. Set `logging.level: DEBUG` in `config.yaml`
to also capture full judge prompts and converted page texts. The console
shows only the tqdm progress bar, status narration, and warnings.

In addition, every recognized page appends one row to the cumulative
statistics file `logs/conversion_stats.csv`:

| Column | Content |
|---|---|
| `file` | Name of the processed PDF file. |
| `llm_model` | Judge LLM from `config.yaml` (`agent.model`). |
| `vlm_model` | VLM from `config.yaml` (`vlm.model`). |
| `page` | Absolute 1-based page number. |
| `method` | Method the page finished with: `parsing` (docling), `ocr` (docling+OCR), `vlm`, or `failed` (no method produced an acceptable result). |
| `finished_at` | Page completion timestamp, same format as the log (`2026-12-13 01:34:53,181`). |

Example row:

```csv
stratec-gesac-razvertki-2025.pdf,google/gemma-4-31b-it,google/gemma-4-31b-it,7,vlm,2026-12-13 01:34:53,181
```

## Usage

**Batch mode** — convert every PDF in `raw_data_dir` (results go to
`processed_data_dir`; two progress bars: file queue + pages of the current
file; files failing inspection are skipped with a warning):

```sh
uv run aipdf2md
```

**Single file** — `-o` is required together with `-i`:

```sh
uv run aipdf2md -i data/raw/stratec-gesac-razvertki-2025.pdf -o out/razvertki.md
```

With a page range (1-based, inclusive):

```sh
uv run aipdf2md -i data/raw/stratec-gesac-razvertki-2025.pdf -o out/pages.md -s 3 -e 5
```

`--start` and `--end` may be used independently: only `-s 10` converts from
page 10 to the end, only `-e 10` converts pages 1-10. A single page is a
range of one (`-s 5 -e 5`). Without `-i`, the `-o`, `-s` and `-e` options
are ignored (a warning is printed).

Use an alternative configuration file:

```sh
uv run aipdf2md -c configs/experiment.yaml
```

Default output naming in `processed_data_dir`:

- whole document → `<name>.md`
- page range → `<name>_pages_<S>-<E>.md`
- single page → `<name>_page_<N>.md`

Each page is appended to the output file right after conversion, so an
interrupted run keeps all finished pages. A tqdm progress bar and status
narration (in English) show the triage decisions live; the final report
lists the output path and the conversion method used per page (docling,
docling+OCR, or VLM).

## Repository layout

```
AIpdf2md/
├── src/aipdf2md/       # the package: cli, agent, tools, prompts, config, log
├── data/
│   ├── raw/            # source PDFs (gitignored)
│   ├── interim/        # intermediate files (gitignored)
│   └── processed/      # final Markdown output (gitignored)
├── notebooks/          # Jupyter experiments
├── logs/               # run logs (gitignored)
├── config.yaml         # agent / VLM / OCR configuration
├── .env                # secrets (gitignored), see .env.example
├── pyproject.toml      # project metadata and dependencies (uv)
└── ruff.toml           # lint + format configuration
```
