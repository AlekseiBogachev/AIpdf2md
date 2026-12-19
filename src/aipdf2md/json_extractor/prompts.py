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
between the markers below.
"""
