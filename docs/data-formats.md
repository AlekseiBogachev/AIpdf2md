# Data formats

[Documentation index](README.md)

This document defines the directory contract between pipeline stages and
the artifacts consumed by validation, databases and RAG indexing.

## Data layout

Workflow data lives under `data/` and is gitignored:

```text
data/
├── raw/
│   └── <catalog>.pdf
├── interim/
│   ├── checkpoints.sqlite
│   ├── json_extractor.sqlite
│   └── repair_backup/
│       └── <timestamp>/
│           └── <catalog>/
│               └── page_NNN.md
└── processed/
    ├── markdown/
    │   └── <catalog>/
    │       └── page_NNN.md
    └── json/
        └── <catalog>/
            ├── card.json
            ├── records.jsonl
            ├── pages.jsonl
            └── failures.jsonl
```

Output directories are created on first write. Empty `data/processed/` and
`data/interim/` directories are valid starting states.

`<catalog>` is the source PDF stem everywhere: Markdown and JSON directory
names, the `catalog` field of cards and records, `--catalog` selection and
the record ID hash. Path construction is centralized in
`aipdf2md.data_layout`.

## File selection by stage

Only immediate subdirectories of the Markdown root are catalogs. Plain
`.md` files in that root are ignored by later stages.

| Stage | Inputs | Outputs or selection behavior |
|---|---|---|
| `convert` | PDFs from `pdf_parser.input_dir`, or one `-i` PDF | Batch `--split-pages` writes `<pdf_parser.output_dir>/<catalog>/page_NNN.md`; single-file CLI writes the explicit `-o` path |
| `repair` | `<pdf_parser.output_dir>/<catalog>/page_NNN.md` and the matching source PDF | Replaces pages in place and backs up originals under `pdf_parser.repair.backup_dir` |
| `cards` | Catalogs under `json_extractor.input_dir` | Writes `<json_extractor.output_dir>/<catalog>/card.json`; existing cards are kept unless `--force` is used |
| `extract` | Catalogs, Markdown pages and `card.json` | Writes `records.jsonl`, `pages.jsonl` and `failures.jsonl`; retry mode selects pages named by the failure file |
| `validate` | Markdown pages and the three JSONL extraction artifacts | Reports validation results; catalogs without `records.jsonl` are skipped |

A single-file conversion intended for downstream stages should therefore
use a command like:

```sh
uv run aipdf2md convert \
  -i data/raw/catalog.pdf \
  -o data/processed/markdown/catalog \
  --split-pages
```

## Catalog cards

`card.json` is a `CatalogCard`: structured catalog-level context used to
interpret product tables and backfill series facts.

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
  "units_glossary": {
    "DC": "диаметр резания, мм",
    "OAL": "общая длина, мм"
  },
  "material_groups": "P1-P4 — стали <35 HRC; M1-M3 — нержавеющие стали; N — цветные металлы",
  "notes": null,
  "source_pages": [1, 2, 5, 6]
}
```

`series_map` maps a marketing series code to its designation, tool type,
operation, standard, material and printed page range. `source_pages`
records the pages used to build the card. Other fields preserve the catalog
edition, domain, units and material conventions.

The Pydantic definition is in
[`src/aipdf2md/json_extractor/schema.py`](../src/aipdf2md/json_extractor/schema.py).

## Tool records

Each non-empty line of `records.jsonl` is a `ToolRecord`:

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

Important field groups:

- **Identity:** deterministic `id`, source `article`, `catalog` and
  `record_kind` (`tool`, `spare_part` or `cutting_conditions`).
- **Provenance:** absolute `page`, `source_page_file` and zero-based
  `table_index`.
- **Semantics:** type, operation, series, designation, standard and
  material fields.
- **Extraction metadata:** `filled_from_card` lists card-backfilled fields,
  or is `null` when everything came from the page; `warnings` contains
  extraction warnings.

A model-provided series is retained only when supported by the card or page
text. Otherwise it is dropped and a warning is added.

## Parameter normalization

The model copies raw cells; deterministic code assigns typed values:

- decimal comma: `2,000` → `2.0`;
- spaced thousands: `4 000` → `4000`;
- numeric range: `10–20` → `[10, 20]`;
- non-numeric or structured text such as `M2-M10`, `12/3` and `●` remains a
  verbatim string.

Units come from headers. For example, `Размеры (мм) - A` produces parameter
name `A` and unit `mm`.

Material-group tables fill `workpiece_materials` on tool records.
Cutting-conditions tables produce their own typed records and summary
strings on matching tool records.

## Page audit

`pages.jsonl` contains one current audit line per processed page. The main
writer replaces a page's previous line, making retries idempotent.

A normal extraction audit line looks like:

```json
{
  "page": 47,
  "tables": [{"index": 0, "kind": "product"}],
  "records": 3,
  "failed_chunks": 0,
  "finished_at": "2026-12-13 01:34:53"
}
```

`tables` contains per-chunk entries for extracted tables. A long table can
therefore contribute several entries with the same `index`. Header-only
tables contribute explicit per-table `empty` entries and require no LLM
call:

```json
{
  "page": 1,
  "tables": [{"index": 0, "kind": "empty"}],
  "records": 0,
  "failed_chunks": 0,
  "finished_at": "2026-12-13 01:34:53"
}
```

## Extraction failures

Each line of `failures.jsonl` records a failed table chunk or an unexpected
page-worker exception:

```json
{
  "page": 47,
  "table_index": 0,
  "chunk_index": 1,
  "error": "Request timed out",
  "failed_at": "2026-12-13 01:34:53"
}
```

`table_index` and `chunk_index` identify the failed chunk. A page-level
worker failure uses `-1` for both fields. The error string and timestamp
are stored as `error` and `failed_at`.

`--retry-failed` collects distinct page numbers from this file and reruns
all chunks on each selected page. See
[Failures and retries](operations.md#failures-and-retries).

## Output validation relationships

Validation uses the artifacts together:

- `records.jsonl` supplies parsed records, duplicate IDs and pages with
  output;
- `failures.jsonl` explains pages whose extraction did not complete;
- `pages.jsonl` supplies per-page record counts and table-kind
  explanations;
- the source Markdown is scanned again to find table-bearing pages.

A zero-record page is not a coverage finding when it has a failure or all
recorded table kinds are explained (`toc`, `material_groups`, `other` or
`empty`). Legacy empty audit lists remain accepted; see
[Compatibility and migration](operations.md#compatibility-and-migration).
The command's checks and exit-code behavior are described in
[Validate](usage.md#validate).
