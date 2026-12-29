"""Prompts of the JSON extraction stage (English only)."""

CARD_PROMPT = """\
You are given selected pages of a technical tooling catalog (title \
pages, the table of contents, nomenclature/legend sections). Build a \
structured "catalog card": the facts about the whole catalog that a \
later stage needs to interpret its product tables.

Rules:

- Copy every value verbatim from the text. Never translate, normalize, \
or complete by guessing; the catalog is written in Russian and the \
values must stay as printed.
- manufacturer: the tool manufacturer brand (e.g. GESAC, TACTIC), NOT \
the distributor.
- series_map: every marketing series/group code of the catalog (e.g. \
PM81, FMB601, R02-ALN) mapped to what the catalog states about it: \
designation, tool_type, operation, standard (DIN/ISO/GOST/…), \
tool_material (grade/coating), and the page range where its products \
are listed (from the table of contents).
- units_glossary: parameter abbreviations used in the catalog's \
dimension tables (e.g. DC, DMM, OAL, LPR, ZEFF) mapped to their \
meaning/units — only when a legend or nomenclature section defines \
them.
- material_groups: the catalog's workpiece-material group conventions \
(e.g. P/M/N/H groups with hardness ranges), as one concise string.
- notes: peculiarities worth knowing when reading the catalog's tables \
(e.g. "cutting conditions are listed in a separate section", \
"transposed tables are common").
- Leave a field null when the pages do not state it.

The pages (Markdown, each starting with its `## Page N` heading) are \
between the markers below. When a page was too long, its middle was \
cut out and replaced with the marker \
`<<< MIDDLE OF THE PAGE OMITTED FOR LENGTH >>>` — that is a deliberate \
shortening, not a defect of the catalog.
"""

EXTRACT_TABLE_PROMPT = """\
You extract structured tooling positions from ONE Markdown table of a \
technical tooling catalog (Russian). You also get the page's context \
(headings and text paragraphs) and a slice of the catalog card.

Classify the table:

- product — orderable tooling positions with an order code (артикул, \
код для заказа, обозначение);
- spare_parts — spare parts (ЗИП: shims, screws, clamps, keys);
- cutting_conditions — machining parameters (скорость, подача, f, S, \
ae, ap) per material or per size;
- material_groups — workpiece-material group applicability;
- toc — table of contents / series overview;
- other — anything else.

Layout may be transposed: some tables list order codes as ROWS and \
parameters as COLUMNS, others list order codes as the HEADER ROW and \
parameters as rows. Map the semantics — never assume an orientation.

Rules:

- Copy every value VERBATIM into `raw`. Never translate, normalize, \
round, or complete numbers and codes (a decimal comma stays a comma). \
Normalization is done later by code.
- `article`: the order code exactly as printed; if it is truncated in \
the source (e.g. ends with a dangling dash), copy it as-is and add a \
warning. For cutting_conditions rows without an order code, use the \
row key as printed (a size like `D6R0.5` or a material-group label).
- `parameters`: every OTHER column (or row, when transposed) as \
{name, raw, unit}. `name` is the header as printed; `unit` comes from \
the header when it states one (`Размеры (мм) - A` -> name `A`, unit \
`mm`; `f (мм/мин)` -> name `f`, unit `мм/мин`), otherwise null. Skip \
empty cells and cells whose column is another order-code column. Keep \
availability/applicability symbols (● ○ √ ⨯) as raw strings.
- Skip body rows that merely repeat the header (multi-section tables). \
Never invent rows, codes, or values.
- Split-and-fill glued cells: if an order-code cell contains multiple \
codes glued together (e.g. ``TT-NR200.060.R005 TT-NR200.060.R010``), \
create one item per code, duplicating the parameter values from that \
row. If a parameter cell contains multiple values glued together (e.g. \
``0.1 0.05``), create one item per value, duplicating the other \
parameters.
- Table-level fields (series, tool_type, operation, designation, \
standard, tool_material, workpiece_materials, compatible_tools, \
cutting_conditions): fill them from the table itself, the page \
context, or the card slice; leave null when not stated. `series` is \
the marketing series/group code (often a page heading like `## FMB601`).
- For material_groups tables, list the stated group labels (e.g. \
P1-P2, M1-M3) in `material_groups` and leave `items` empty.
- For toc and other tables, leave `items` empty.

Output only the structured result.
"""

PAGE_FALLBACK_PROMPT = """\
You extract structured tooling positions from the RAW TEXT of one \
tooling-catalog page whose table was broken during conversion \
(collapsed into one cell or one line). The same rules apply as for \
table extraction:

- Copy every value VERBATIM into `raw`; never translate, normalize, \
round, or complete numbers and codes.
- Reconstruct the table structure semantically: one item per order \
code, every other parameter as {name, raw, unit}; `article` exactly as \
printed (if truncated, copy as-is and add a warning).
- Table-level fields (series, tool_type, operation, designation, \
standard, tool_material, workpiece_materials, compatible_tools, \
cutting_conditions) come from the page context or the card slice; \
leave null when not stated.
- Always add a warning noting the page was extracted from broken raw \
text.
- Split-and-fill glued cells: if an order-code cell contains multiple \
codes glued together, create one item per code, duplicating the \
parameter values. If a parameter cell contains multiple values glued \
together, create one item per value, duplicating the other parameters.

Output only the structured result.
"""
