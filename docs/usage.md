# Pipeline usage

[Documentation index](README.md)

This guide describes the five pipeline commands in execution order. Run
all commands from the project root. See [Configuration](configuration.md)
for provider settings and [Data formats](data-formats.md) for artifact
schemas.

## Pipeline contract

The workflow is:

```text
PDF → convert → repair (optional but recommended) → cards → extract → validate
```

For downstream stages, a catalog must be a directory of per-page Markdown
files:

```text
data/processed/markdown/<catalog>/page_NNN.md
```

Use `convert --split-pages` to create this layout. Combined Markdown files
written directly into the Markdown root are ignored by `repair`, `cards`,
`extract` and `validate`.

A catalog ID is the source PDF stem. The `--catalog` option of later stages
uses this same ID.

Bare `aipdf2md` prints help; it does not start conversion. Use
`aipdf2md <command> --help` for the current options of a command.

## Convert

`convert` processes each page through a quality triage chain and keeps the
first acceptable result:

1. **docling without OCR** extracts the PDF text layer.
2. **docling with OCR** handles missing or broken text layers.
3. **A vision-language model** transcribes a rasterized page as the final
   fallback.

The quality judge evaluates docling candidates. VLM output is the final
fallback and is not judged during conversion.

### Commands

| Scenario | Command |
|---|---|
| Batch, combined Markdown per PDF | `uv run aipdf2md convert` |
| **Batch for the downstream pipeline** | `uv run aipdf2md convert --split-pages` |
| Resume batch | `uv run aipdf2md convert --resume` |
| Single file | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog.md` |
| Pages 3–5 | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/pages.md -s 3 -e 5` |
| Page 5 only | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/page5.md -s 5 -e 5` |
| Page 10 to the end | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/tail.md -s 10` |
| First 10 pages | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/head.md -e 10` |
| Single file, per-page output | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog --split-pages` |
| Resume a single-file run | `uv run aipdf2md convert -i data/raw/catalog.pdf -o out/catalog.md --resume` |
| Alternative config | `uv run aipdf2md convert -c configs/experiment.yaml` |

`-o` is required with `-i`. `--start` and `--end` are 1-based and
inclusive, and each can be used independently. Without `-i`, the CLI
ignores `-o`, `-s` and `-e` with a warning. `--split-pages` applies to
every file in a batch.

### Output naming

Without `--split-pages`, direct Python calls with `output_file=None` and
the `make_output_path` helper use these defaults under
`pdf_parser.output_dir`:

- whole document → `<name>.md`;
- page range → `<name>_pages_<S>-<E>.md`;
- single page → `<name>_page_<N>.md`.

The single-file CLI instead uses the explicit `-o` path. With
`--split-pages`, `-o` names the pages directory. Batch split mode writes
`<pdf_parser.output_dir>/<name>/page_<NNN>.md`.

Page numbers are absolute and zero-padded to the width of the document's
page count. Every page starts with a `## Page N` heading. Fresh runs
overwrite pages in the converted range but never delete page files outside
that range.

Pages are written as soon as conversion finishes. Batch mode shows the
current-file page bar and, when more than one PDF is queued, a file-queue
bar. Files that fail inspection are skipped with a warning.

Single-file reports list the output path and method per page; batch reports
contain per-file outcomes. A single-file report also lists pages that
failed every method.
See [Logging and tracing](operations.md#logging-and-tracing) for batch page
details.

## Repair

`repair` finds pages whose product tables or order codes broke during
conversion. It can re-transcribe candidates from the source PDF with the
VLM, then replaces a page only when the old-versus-new judge finds the new
version structurally better.

Start with detection only:

```sh
uv run aipdf2md repair --detect-only
```

This performs no judge or VLM calls and changes no page files. Other common
commands are:

```sh
uv run aipdf2md repair
uv run aipdf2md repair --catalog tactic-sverla-monolitnye-2026
uv run aipdf2md repair --catalog stratec-gesac-frezernyj-instrument-2025 --pages 3,19
uv run aipdf2md repair --resume
```

A manual `--pages` list requires `--catalog` in the CLI. It bypasses
heuristic detection and the confirm judge. With both `--pages` and
`--detect-only`, the report contains only the manual candidate count;
automatic detection-only reports include page files and triggers.

### Detection heuristics

| Heuristic | Signature |
|---|---|
| `collapsed_table` | A single-column table has a huge digit-dense cell containing the glued table. |
| `code_dash_rate` | At least 50% of order-code values end with a dangling dash. |
| `code_empty` | The order-code column contains empty cells. |
| `shape_outlier` | Rows are much shorter than the modal code shape, which must cover at least 80% of values. |
| `row_width_mismatch` | A body row has a different cell count from the header. |
| `vanished_table` | A digit-dense page with catalog vocabulary has no pipe table. |
| `toc_scramble` | A TOC-like page has glued page numbers, bare-number lines or detached bullet titles. |
| `multi_code_cell` | At least two whitespace-separated parts of an order-code cell have identical shape skeletons. |
| `multi_value_cell` | At least two rows contain multi-number cells in the same column. |
| `sparse_table` | A table with at least five rows has at least 30% empty cells and a fully empty column. |

The order-code column is found through Russian and English header keywords.
For duplicated multi-level headers, the matching column with the lowest
empty-cell rate wins.

Manual candidates, collapsed tables and sparse tables skip confirmation.
Other heuristic candidates are confirmed by the judge unless
`pdf_parser.repair.confirm_with_llm` is `false`. A false alarm is skipped
without a VLM call.

Overwritten originals are backed up under
`<pdf_parser.repair.backup_dir>/<timestamp>/<catalog>/`. A rejected or
failed re-transcription leaves the original page unchanged.

## Cards

A catalog card contains context that product pages may not repeat:
manufacturer, series map, units glossary and workpiece-material
conventions. It is built once per catalog with one structured-output LLM
call.

```sh
uv run aipdf2md cards
uv run aipdf2md cards --catalog stratec-tactic-metchiki-2026
uv run aipdf2md cards --force
```

Existing cards are kept unless `--force` is supplied. Review the generated
card before a large extraction run and correct it manually if necessary.
See [Catalog cards](data-formats.md#catalog-cards) for the JSON structure.

Card-building pages are selected deterministically: the first three and
last four pages, plus pages with TOC/legend markers, in ascending order and
capped at 12 pages. Markers include the heading stems
`обозначени`/`номенклатур` (matched in headings only) and the phrase
`обрабатываемых материалов` anywhere on a page. Manufacturer names are
normalized through a case-insensitive brand map to canonical uppercase
brands; unknown brands pass through with a warning.

Extraction lazily builds a missing card. If that build or save fails, it
warns and continues with an empty card; manufacturer then falls back to a
brand inferred from the catalog directory name or `"unknown"`.

## Extract

`extract` creates JSONL records from table-bearing Markdown pages. Most
records represent a tooling position, but an entity can also be:

- a column of a transposed table;
- a cutting-conditions row without an order code;
- one of several items split from a glued source cell.

Long tables are split into row ranges of
`json_extractor.extract.max_rows_per_call`, with the header repeated.
Chunks within a page remain sequential. A collapsed table uses the raw-page
fallback prompt. Header-only tables require no LLM call and are recorded as
`kind: "empty"` in the audit.

```sh
uv run aipdf2md extract --catalog stratec-gesac-razvertki-2025 --limit 5
uv run aipdf2md extract --catalog stratec-tactic-metchiki-2026
uv run aipdf2md extract
uv run aipdf2md extract --retry-failed
uv run aipdf2md extract --resume
```

`--limit` applies only to normal extraction and is ignored with
`--retry-failed`. Retry mode selects every page present in
`failures.jsonl` and reprocesses all chunks on those pages, not just the
failed chunks.

Use [Checkpoints and resume](operations.md#checkpoints-and-resume) before
changing recovery options: `--catalog`, `--limit` and retry mode are part of
the checkpoint thread ID. See [Parallelism and file writes](operations.md#parallelism-and-file-writes)
for concurrency and persistence behavior.

## Validate

`validate` checks extraction output before it is loaded downstream. It has
no command-specific configuration keys: it reads
`json_extractor.input_dir` and `json_extractor.output_dir`.

Its checks are:- **per line:** JSON parsing, `ToolRecord` schema and parameter value
  domain;
- **per record:** empty articles and tool records missing `tool_type` or
  `operation`;
- **cross-record:** duplicate IDs;
- **coverage:** table-bearing pages with zero records, no failure and no
  legitimate explanation.

`toc`, `material_groups`, `other` and `empty` are explained no-record table
kinds. Catalogs without `records.jsonl` are reported as skipped.

```sh
uv run aipdf2md validate
uv run aipdf2md validate --catalog stratec-gesac-razvertki-2025
uv run aipdf2md validate && echo "safe to load"
```

Unparseable lines, schema/domain violations and duplicate IDs produce a
non-zero exit code. Other findings, including coverage findings, are
report-only.

See [Output validation relationships](data-formats.md#output-validation-relationships)
for the roles of records, audit and failure files.
