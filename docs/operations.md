# Operations

[Documentation index](README.md)

This document covers runtime behavior, recovery, observability and common
operational problems. Command syntax is in [Pipeline usage](usage.md);
setting definitions are in [Configuration](configuration.md).

## Checkpoints and resume

Conversion, repair and extraction use LangGraph checkpoints in SQLite.
A deterministic thread ID acts as a save-slot name.

| Command | Default checkpoint | Thread-ID inputs | Recovery scope |
|---|---|---|---|
| `convert` | `data/interim/checkpoints.sqlite` | Input, output, page range and split mode | Graph resumes at its last node; completed page writes are preserved |
| `repair` | `data/interim/checkpoints.sqlite` | Catalog, detect-only mode and manual pages | Graph resumes at its last node in the repair candidate flow |
| `extract` | `data/interim/json_extractor.sqlite` | Catalog, limit and retry mode | One catalog; pages completed after the last node checkpoint are rerun |

Thread IDs do **not** include `config_path` or configuration contents.
Changing only `-c` can therefore reuse a slot. For `extract`, changing
`--catalog` or `--limit` selects another slot rather than narrowing an
interrupted run.

### Normal and resumed runs

- A normal run starts fresh. Existing conversion output is overwritten;
  split-page files outside the converted range are not deleted.
- Resume by repeating the **same command** with `--resume`.
- Resuming a finished run prints that it is already finished and changes
  nothing.
- Page writes are idempotent. Extraction page blocks are replaced rather
  than appended again.
- Extraction checkpoints have catalog granularity. Finished page results
  remain on disk, but rerunning an interrupted catalog can repeat LLM calls
  for pages processed after the last checkpoint.

Example:

```sh
uv run aipdf2md convert --split-pages
uv run aipdf2md convert --split-pages --resume
```

For a separately scoped extraction recovery, start a fresh run with the
desired `--catalog` or `--limit`; do not expect those changes to resume the
original thread.

### Checkpoint inspection and reset

Stored conversion threads can be inspected with:

```python
from langgraph.checkpoint.sqlite import SqliteSaver

with SqliteSaver.from_conn_string("data/interim/checkpoints.sqlite") as cp:
    print({t.config["configurable"]["thread_id"] for t in cp.list(None)})
```

Run only one `aipdf2md` process per checkpoint database. Old threads
accumulate. Deleting a checkpoint database or changing its configured path
resets all runs stored there; back it up first if its history matters.

## Parallelism and file writes

Pages within an extraction catalog are independent. Most extraction time is
spent waiting for model responses, so pages are processed in parallel.

- `json_extractor.extract.concurrency` controls active pages. `1` is
  sequential; the shipped config uses `10`.
- Chunks inside one page remain sequential.
- Completed pages are consumed in completion order.
- Workers do not write output files. The main thread writes records,
  failures and audit blocks for each completed page.
- Per-page replacement makes file writes idempotent and independent of
  completion order.

Use a lower concurrency when a provider has strict rate limits. See
[Extraction implementation](architecture.md#extraction-implementation) for
the LangChain execution details.

## Failures and retries

| Area | Failure behavior | Recovery |
|---|---|---|
| Conversion judge | A failed invocation or response adaptation returns a negative verdict | Triage escalates to the next conversion method |
| Repair confirm judge | Failure produces `broken=False` | Candidate is not repaired in that run |
| Repair accept judge | Failure produces `better=False` | Original page is kept |
| VLM conversion | Empty responses are retried; exhausted attempts produce a failed-page placeholder | Reconvert the affected file or page range |
| Extraction chunk | Error is recorded with page/table/chunk indices; other chunks continue | Run `extract --retry-failed` |
| Extraction worker | Error is recorded with table/chunk indices `-1` | Run `extract --retry-failed` |

Extraction retry mode processes every chunk on every page present in
`failures.jsonl`. `--limit` does not restrict this mode. See
[Extraction failures](data-formats.md#extraction-failures) for the JSONL
format.

## VLM response problems

### Empty responses

Reasoning-style models can spend their output budget on hidden reasoning
and return empty content. Providers can also return empty responses on cold
starts or mid-stream failures; see, for example, the
[OpenRouter error documentation](https://openrouter.ai/docs/api_reference/errors-and-debugging).

The pipeline retries an empty response up to the configured total
`pdf_parser.vlm.retries` attempts. Exhausted attempts mark the page failed,
write an `*ERROR: ...*` placeholder and continue the run.

Each request logs `finish_reason`. If empty responses end with
`finish_reason=length`, increase `pdf_parser.vlm.max_tokens` or choose a
non-reasoning vision model.

### Truncated responses

A response with `finish_reason=length` is kept as-is but produces a console
and log warning. The page is not marked failed automatically, so inspect it
before using the output.

Increase `pdf_parser.vlm.max_tokens`, set it to `null` to use the model's own
limit, or select a model with a larger output limit. Re-run affected files
or page ranges after changing the setting.

Single-file conversion reports include a `Failed pages` list. Batch reports
contain only per-file outcomes; use logs and CSV statistics for page-level
details.

## Logging and tracing

Every configured run creates a timestamped rotating log under `logs/`, for
example `logs/2026_12_13T01_30_00-aipdf2md.log`. Rotation uses
`logging.max_bytes` and `logging.backup_count`.

Logs include tool calls, judge verdicts, VLM requests and final reports.
`logging.level: DEBUG` also captures full judge prompts/requests and
converted page text. Console logging is limited to warnings plus tqdm
progress and status narration.

### Conversion statistics

Every recognized conversion page appends a row to
`logs/conversion_stats.csv`:

| Column | Content |
|---|---|
| `file` | Processed PDF file name |
| `judge_backend` | `chat` or `jev` |
| `judge_model` | Chat model, successful Jev response snapshot, or configured Jev alias after failure |
| `vlm_model` | Configured `pdf_parser.vlm.model` |
| `page` | Absolute 1-based page number |
| `method` | `parsing`, `ocr`, `vlm` or `failed` |
| `judge_probability` | Last Jev `noul` probability; empty for chat or failed judge calls |
| `judge_threshold` | Jev threshold used for the decision; empty for chat |
| `finished_at` | Completion timestamp in log timestamp format |

For pages completed by VLM or marked failed, the recorded Jev decision is
the rejected OCR verdict because VLM output is not judged during
conversion.

Example:

```csv
stratec-gesac-razvertki-2025.pdf,jev,typesafe/jev-1.16,qwen/qwen3-vl-235b-a22b-instruct,7,vlm,0.04,0.5,"2026-12-25 01:34:53,181"
```

### LangSmith

Set `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` to trace graph nodes
and model calls with LangSmith. Tracing is optional and off by default.
Traces can contain page content and prompts; apply the same confidentiality
controls as for logs.

Example:

```sh
LANGSMITH_TRACING=true LANGSMITH_API_KEY=... \
  uv run aipdf2md convert --split-pages
```

## Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `cards` or `extract` finds no catalogs after conversion | Conversion produced combined `.md` files in the Markdown root | Re-run conversion with `--split-pages` and per-catalog output directories |
| Config file is reported missing | Command is not running from the project root, or the explicit path is wrong | Run from the project root or pass `-c/--config-path` |
| `.env` warning appears | No `./.env` exists | Create it from `.env.example`, or provide variables in the process environment |
| Structured-output call fails | Selected provider/model does not support the required structured-output mode | Choose a compatible model or provider; see [Provider requirements](configuration.md#provider-requirements) |
| VLM response is empty | Output budget was consumed, cold start or provider interruption | Inspect `finish_reason`; adjust `max_tokens`, retries or model |
| Markdown ends abruptly with a length warning | VLM reached its output token limit | Increase the limit or change models, then reconvert affected pages |
| Resume starts a different extraction scope | Catalog, limit or retry mode changed the thread ID | Repeat the original command; start a fresh scoped run if needed |
| Resume reuses a slot after config changes | Config path/content is not part of the thread ID | Use a fresh run or a separate checkpoint path when configuration identity must change |
| `--retry-failed --limit 1` processes several pages | Limit is normal-extraction-only | Restrict retry by catalog or edit the failure-file scope deliberately before retrying |
| Batch report has no failed-page details | Batch reports contain per-file outcomes only | Inspect the run log and `conversion_stats.csv` |
| Validation reports table-bearing pages after a pilot | `--limit` intentionally left pages unprocessed | Treat coverage as a soft finding or run the full selected catalog when ready |

## Compatibility and migration

- **Parallel extraction checkpoints:** threads created by the older
  per-page-node extraction graph are not resumable with the current state
  schema. Start a fresh extraction run; delete the old checkpoint database
  only if its stored runs are no longer needed.
- **Page audit:** old header-only pages can have an empty `tables` list.
  Coverage still accepts those legacy lines. Current extraction writes an
  explicit `kind: "empty"` entry.
- **Conversion statistics:** when an older CSV header is found, the file is
  archived as `conversion_stats.legacy-<timestamp>.csv` and a new file with
  the current header is started.
- **CLI entry point:** bare `aipdf2md` now prints help. Use the explicit
  `convert` subcommand where an older workflow invoked bare `aipdf2md`.
