# Configuration

[Documentation index](README.md)

The CLI reads `config.yaml` from the current working directory unless
`-c/--config-path` is supplied. It does not search parent directories.
Commands in this documentation assume the project root is the working
directory.

## Environment variables

At startup, `load_env()` reads `./.env` with `override=True`. Values from
the file replace already exported shell variables with the same names. A
missing `.env` is not fatal: a warning is logged and the existing
environment is used.

| Variable | Description |
|---|---|
| `OPENAI_API_KEY` | Required API key for the OpenAI-compatible provider and for the Jev backend. |
| `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` | Optional proxy settings. |

Create the file from the template:

```sh
cp .env.example .env
```

Keep API keys out of `config.yaml` and version control.

## Provider requirements

`provider.base_url` selects the OpenAI-compatible endpoint used by the chat
judge, VLM and extraction model. Providers can include OpenRouter, vLLM,
LM Studio, DeepSeek, official OpenAI or another compatible service. An
OpenAI-compatible HTTP API alone does not guarantee every required
capability.

| Consumer | Required provider capability |
|---|---|
| Chat judge | Chat model with structured-output support through `ChatOpenAI.with_structured_output` |
| VLM fallback and repair | Vision-language model accepting rasterized page images |
| Cards and extraction | Chat model with structured-output support for the Pydantic response schemas |
| Jev judge | TypeSafe System One endpoint at `pdf_parser.judge.jev.base_url`, separate from `provider.base_url` |

The configured model IDs must exist at the selected endpoint. Jev uses the
same `OPENAI_API_KEY` but its own API root and model alias. See
[Judge architecture](architecture.md#judge-architecture) for its typed
request and verdict behavior.

## Minimal configuration

The shipped [config.yaml](../config.yaml) is a working starting point for
RouterAI. The essential provider/model choices are:

```yaml
provider:
  base_url: https://routerai.ru/api/v1

pdf_parser:
  judge:
    backend: chat
    model: google/gemini-3.5-flash-lite
  vlm:
    model: qwen/qwen3-vl-235b-a22b-instruct

json_extractor:
  model: qwen/qwen3-235b-a22b-2507
```

All other keys can be omitted to use schema defaults. Use the full reference
below when changing paths, limits, retries, OCR, heuristics or concurrency.

## Full configuration reference

```yaml
# OpenAI-compatible provider shared by all LLM/VLM calls.
# The API key is read from OPENAI_API_KEY (.env), never from this file.
provider:
  base_url: https://routerai.ru/api/v1
  # base_url: https://openrouter.ai/api/v1

pdf_parser:                  # PDF -> Markdown stage: `aipdf2md convert` and
                             # `aipdf2md repair` (repair also consumes this
                             # group's judge/vlm/input_dir/output_dir/checkpoint
                             # in addition to its own repair.* settings)
  input_dir: ./data/raw      # source PDFs (batch convert + repair source)
  output_dir: ./data/processed/markdown
                             # converted Markdown: one directory per catalog
                             # (<output_dir>/<catalog>/page_NNN.md)
  checkpoint: data/interim/checkpoints.sqlite
                             # LangGraph run checkpoints (convert + repair)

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
                             # generation — a runaway response dies here,
                             # not at the model's ceiling
    timeout: 120             # per-request timeout, seconds (both backends)
    max_retries: 0           # client-side retries (0 = fail fast and escalate;
                             # both backends)
    jev:                     # jev backend only: TypeSafe Jev decision model
                             # answering typed questions about the page text
                             # with a probability instead of generated text;
                             # authenticates with OPENAI_API_KEY
      model: "~typesafe/jev-latest"
                             # Jev model alias: `~typesafe/jev-latest` follows
                             # the current Jev release on RouterAI; the
                             # response's pinned snapshot (e.g.
                             # `typesafe/jev-1.16`) is logged and written to
                             # the stats CSV instead
      base_url: https://routerai.ru/api
                             # TypeSafe API root; the client posts to
                             # `<base_url>/v1/systemone` (= provider.base_url
                             # without the `/v1` suffix; OpenRouter:
                             # https://openrouter.ai/api)
      threshold: 0.5         # verdict cut-off: noul >= threshold means "yes"
                             # (acceptable / broken / better), below means
                             # "no"; range [0, 1]

  vlm:                       # vision model, last-resort page transcription
                             # (conversion fallback and repair)
    model: qwen/qwen3-vl-235b-a22b-instruct
    temperature: 0.0
    max_tokens: 16384        # client-side cap on output tokens (the largest
                             # observed pages, ~25K chars, need roughly
                             # 8-12K tokens); null = no cap (the model's own
                             # limit applies — runaway risk)
    dpi: 200                 # rasterization resolution for page images
    retries: 3               # total attempts per page (1 = no retries)

  ocr:
    dpi: 300                 # rasterization resolution used by docling OCR

  repair:                    # the broken-page repair pass (see docs/usage.md
                             # "Repair")
    backup_dir: data/interim/repair_backup
                             # originals of pages overwritten by repair
    confirm_with_llm: true   # LLM-confirms heuristic candidates before
                             # spending VLM calls on them
    heuristics:              # suspicion thresholds of the repair detector
                             # (defaults = behavior the corpus was validated
                             # with; tune only with an accuracy sweep)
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
                             # (validate has no own settings; it reads this
                             # group's input_dir/output_dir)
  input_dir: ./data/processed/markdown
                             # converted Markdown (= pdf_parser.output_dir
                             # by default, but set independently)
  output_dir: ./data/processed/json
                             # per-catalog artifacts:
                             # <output_dir>/<catalog>/{card.json,
                             # records.jsonl,pages.jsonl,failures.jsonl}
  checkpoint: data/interim/json_extractor.sqlite
                             # extract run checkpoints

  model: qwen/qwen3-235b-a22b-2507
  temperature: 0.0
  max_tokens: 32768          # cap on a single card/table response; reasoning
                             # models may burn 16K on thinking before emitting
  timeout: 120               # per-request timeout, seconds
  max_retries: 0             # client-side retries (0 = fail fast; pages with
                             # failed chunks are reprocessed by --retry-failed)

  cards:                     # catalog-card building (aipdf2md cards)
    max_context_chars: 60000 # approximate source-text budget for the card
                             # prompt; each picked page keeps at least 200
                             # chars, with separators and omission markers
                             # added on top

  extract:                   # per-table extraction (aipdf2md extract)
    max_rows_per_call: 60    # long tables are extracted in row ranges of
                             # this size, header repeated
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

## Defaults and validation

Unknown keys fail at startup. `pdf_parser.judge.backend` must be `chat` or
`jev`, and `pdf_parser.judge.jev.threshold` must be in `[0, 1]`.

Three model keys have no schema fallback:

- `pdf_parser.judge.model`, required only for the `chat` backend;
- `pdf_parser.vlm.model`;
- `json_extractor.model`.

Other keys use the dataclass defaults in `src/aipdf2md/config.py`. Most match
the shipped file. The exceptions are:

| Key | Schema default | Shipped value |
|---|---:|---:|
| `provider.base_url` | `https://openrouter.ai/api/v1` | `https://routerai.ru/api/v1` |
| `json_extractor.extract.max_context_chars` | `12000` | `24000` |
| `json_extractor.extract.concurrency` | `1` | `10` |

## Character budgets

`judge.max_chars`, `cards.max_context_chars` and
`extract.max_context_chars` are approximate source-text budgets, not strict
output-length limits. Omission markers and joining separators add
characters. Card building also retains at least 200 source characters per
selected page when truncating.

Extraction applies its context budget both to text surrounding a table and
to the full raw page used by collapsed-table fallback.

## Runtime-related settings

- VLM empty or truncated responses: see
  [VLM response problems](operations.md#vlm-response-problems).
- Extraction concurrency and writes: see
  [Parallelism and file writes](operations.md#parallelism-and-file-writes).
- Log destination and rotation behavior: see
  [Logging and tracing](operations.md#logging-and-tracing).
- Checkpoint paths and resume: see
  [Checkpoints and resume](operations.md#checkpoints-and-resume).
