"""Prompts for the AIpdf2md workflow (English only)."""

JUDGE_PROMPT = """\
You are a quality judge for PDF-to-Markdown conversion results. The \
documents are technical tooling catalogs with complex layouts: tables, \
images, and sometimes corrupted text layers.

Assess whether the given text, extracted from a single PDF page, is an \
acceptable conversion of that page.

A result is ACCEPTABLE when the text is coherent, readable, and appears \
complete for the page. A result is UNACCEPTABLE when it is empty, mostly \
garbled or random characters, obvious mojibake (a corrupted text layer), \
or clearly missing the page's main content (e.g. a dense catalog page \
yielding only a few words).

Table structure matters. When the page's main content is a table, an \
acceptable result preserves it as a Markdown table with a header row, a \
separator row, and one row per entry. A table collapsed into a single \
cell or a single line, or order codes that are visibly truncated or \
missing, make the result UNACCEPTABLE. Glued order codes (multiple \
codes in one cell, e.g. ``TT-NR200.060.R005 TT-NR200.060.R010``) or a \
mostly-empty column against filled siblings (coating markers like \
○/●/√ that were not transcribed) also make the result UNACCEPTABLE. \
Imperfect but readable tables (several misaligned cells, a missing \
value here and there) remain acceptable.

Long texts are shortened for review: the marker
`<<< MIDDLE OF THE PAGE OMITTED FOR LENGTH >>>` means the middle of the
page text was cut out by the pipeline. It is NOT a defect of the page —
never treat this marker as missing or broken content.

Judge ONLY the text between the markers below.
"""

VLM_PROMPT = """\
You are given an image of a single PDF page from a technical tooling \
catalog. Transcribe the page content into clean Markdown:

- Preserve the logical reading order of the page.
- Render every table as a proper Markdown table: a header row, a \
separator row, and exactly one row per entry. NEVER collapse a table \
into a single cell, a single line, or a run of prose.
- One order code per row: if a cell contains multiple codes glued \
together (e.g. ``TT-NR200.060.R005 TT-NR200.060.R010``), split them \
into separate rows, duplicating the other column values.
- Repeat rowspan values per row: if a value spans several rows in the \
original, write it in each row, not just the first.
- Transcribe symbol-image cells as their symbol: coating or \
availability markers printed as images (○/●/√) become the \
corresponding character, not an empty cell.
- If a table is too wide or too long, render it as several Markdown \
tables over row ranges, repeating the header each time — never compress \
or merge rows to save space.
- Read multi-column layouts column by column; never merge two columns \
into one line.
- Copy order codes, article numbers, and part numbers character for \
character; never truncate, abbreviate, or complete them by guessing. If \
a character is unreadable, write `[?]` in its place.
- Keep headings, lists, part numbers, and technical values exactly as \
printed (do not translate or normalize them).
- Describe meaningful images or diagrams in one short sentence each, \
in square brackets, e.g. [Image: cross-section of a drill bit].
- If the page contains no readable text, still describe whatever is \
visible — images, diagrams, or a blank page — but never return an \
empty response.
- Output ONLY the Markdown content, no commentary.
"""

CONFIRM_PROMPT = """\
You verify candidates flagged by deterministic heuristics as pages \
whose tables broke during the PDF-to-Markdown conversion of a \
technical tooling catalog.

Decide whether the page below is genuinely BROKEN, meaning its table \
content is unusable: the table collapsed into a single cell, a single \
line, or a run of prose; order codes are systematically truncated or \
missing; the page is clearly a product table whose table is absent \
entirely; or a multi-column table of contents got scrambled — titles \
and page numbers glued into wrong cells or torn apart (e.g. ``038 \
084`` in one cell, bare numbers as separate lines). Ordinary \
imperfections (a few empty cells, a missing value here and there, \
sparse or misaligned columns) are NOT broken.

The heuristic signals that flagged this page are listed below — treat \
them as hints, not as proof.

Judge ONLY the page text between the markers.
"""

REPAIR_JUDGE_PROMPT = """\
You compare two Markdown transcriptions of the same tooling-catalog \
page and decide whether the NEW one is structurally strictly BETTER \
than the OLD one.

NEW is better only when ALL of the following hold:

- Tables are rendered as proper Markdown tables (header row, separator \
row, one row per entry) — at least as well as in OLD, and strictly \
better where OLD collapsed a table into a single cell, a single line, \
or a run of prose.
- Order codes / article numbers in NEW are complete (not truncated, no \
dangling trailing dashes, no missing values) wherever they are broken \
in OLD, and no order code present in OLD is lost in NEW. NEW is \
better when codes glued in OLD (multiple codes in one cell) are split \
into separate rows, or when empty marker cells in OLD are filled with \
the correct symbols (○/●/√).
- NEW does not lose content present in OLD.

When in doubt, NEW is NOT better.
"""

# Jev (``judge.backend: jev``) prompts. Jev answers one literal yes/no
# question (``Noul``) and names the main defect/improvement (``Choice``);
# each request carries a short question plus boundary descriptions of the
# yes and no outcomes. The page text goes in the ``state`` object, not in
# the question text.

JEV_QUALITY_QUESTION = """\
Is the Markdown text in `markdown` an acceptable conversion of PDF page \
`page`?"""

JEV_QUALITY_CRITERIA_TRUE = """\
The text is coherent, readable, and complete for the page's main content. \
Tables are preserved as Markdown tables with a header row, a separator row, \
and one row per entry. Order codes are complete (not truncated or missing), \
no codes are glued together, and no coating-marker column (○/●/√) is left \
empty against filled siblings. The marker `<<< MIDDLE OF THE PAGE OMITTED \
FOR LENGTH >>>` is a pipeline cut, not a defect. Minor misalignments or a \
missing value here and there remain acceptable."""

JEV_QUALITY_CRITERIA_FALSE = """\
The text is empty, mostly garbled, obvious mojibake (a corrupted text \
layer), or clearly missing the page's main content. Or a table collapsed \
into a single cell or a single line, order codes are systematically \
truncated or missing, codes are glued together in one cell, or a \
coating-marker column is left empty against filled siblings."""

JEV_QUALITY_DEFECT_QUESTION = """\
What is the main defect of the Markdown text in `markdown`?"""

JEV_QUALITY_DEFECT_CRITERIA = {
    "none": "No defect: the conversion is acceptable.",
    "collapsed_table": (
        "A table collapsed into a single cell, a single line, or prose."
    ),
    "garbled_text": "Garbled characters or broken reading order.",
    "missing_content": "The page's main content is missing or mostly absent.",
    "mojibake": "Obvious mojibake from a corrupted text layer.",
    "other": (
        "Any other defect, e.g. glued or truncated order codes or an "
        "untranscribed marker column."
    ),
}

JEV_CONFIRM_QUESTION = """\
Is the Markdown page in `markdown` genuinely broken, meaning its table \
content is unusable?"""

JEV_CONFIRM_CRITERIA_TRUE = """\
The table collapsed into a single cell, a single line, or a run of prose; \
order codes are systematically truncated or missing; the page is clearly a \
product table whose table is absent entirely; or a multi-column table of \
contents is scrambled (titles and page numbers glued into wrong cells or \
torn apart). The signals in `heuristics` are hints, not proof."""

JEV_CONFIRM_CRITERIA_FALSE = """\
The page has only ordinary imperfections: a few empty cells, a missing \
value here and there, sparse or misaligned columns. Its table content \
remains usable."""

JEV_CONFIRM_REASON_QUESTION = """\
Why was the Markdown page in `markdown` flagged as broken?"""

JEV_CONFIRM_REASON_CRITERIA = {
    "broken_table": (
        "The table collapsed into one cell or line, or the product table "
        "is absent."
    ),
    "truncated_codes": ("Order codes are systematically truncated or missing."),
    "toc_scramble": (
        "A table of contents is scrambled: titles and page numbers are "
        "torn apart."
    ),
    "other": "Any other breakage.",
    "none": "No breakage: the page is not broken.",
}

JEV_ACCEPT_QUESTION = """\
Is the Markdown page in `new` structurally strictly better than the \
Markdown page in `old`?"""

JEV_ACCEPT_CRITERIA_TRUE = """\
Tables in `new` are proper Markdown tables (header, separator, one row per \
entry), at least as good as in `old` and strictly better where `old` \
collapsed a table. Order codes broken in `old` are complete in `new`, no \
order code present in `old` is lost, codes glued in `old` are split into \
separate rows, or empty marker cells in `old` are filled with the correct \
symbols (○/●/√). No content present in `old` is lost."""

JEV_ACCEPT_CRITERIA_FALSE = """\
Any table, order-code, or marker improvement is missing, content present \
in `old` is lost, or the two transcriptions are equivalent. When in doubt, \
`new` is not better."""

JEV_ACCEPT_IMPROVEMENT_QUESTION = """\
What is the main structural improvement of `new` over `old`?"""

JEV_ACCEPT_IMPROVEMENT_CRITERIA = {
    "tables_better": ("Tables are proper and better structured than in `old`."),
    "codes_complete": (
        "Broken or glued order codes are complete and split into rows."
    ),
    "symbols_filled": (
        "Empty marker cells are filled with the correct ○/●/√ symbols."
    ),
    "not_better": "No improvement: `old` is at least as good as `new`.",
    "other": "Any other content-preserving improvement.",
}
