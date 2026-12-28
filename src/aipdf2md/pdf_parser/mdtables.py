"""Markdown pipe-table parsing and structural quality heuristics.

The repair stage (``aipdf2md repair``) uses the heuristics to detect
pages whose tables broke during conversion (collapsed tables, truncated
order codes, vanished tables); the JSON extraction stage uses the parser
to split pages into tables and context blocks.
"""

import logging
import re
from dataclasses import dataclass

from aipdf2md.config import HeuristicsConfig

logger = logging.getLogger(__name__)

#: Minimum length of a single cell for the collapsed-table signal.
COLLAPSED_MIN_CELL_LEN = 500
#: Minimum digit share inside a collapsed cell or on a suspicious page.
MIN_DIGIT_DENSITY = 0.05
#: Minimum trailing-dash rate of an order-code column.
CODE_DASH_RATE_MIN = 0.5
#: Minimum keyword hits for the page-level vanished-table signal.
PAGE_KEYWORD_HITS_MIN = 2

#: Header keywords marking the order-code column of a table.
CODE_HEADER_KEYWORDS = (
    "артикул",
    "код для заказа",
    "код заказа",
    "обозначение",
    "article",
    "order code",
    "designation",
)

#: Product-page vocabulary for the page-level vanished-table signal.
CATALOG_KEYWORDS = (
    "артикул",
    "код для заказа",
    "код заказа",
    "обозначение",
    "article",
    "order code",
    "designation",
    "серия",
    "размер",
    "применимость",
    "в наличии",
    "din",
    "iso",
    "гост",
    "dc",
    "dmm",
    "oal",
    "lpr",
    "lu",
    "zeff",
    "dcon",
    "apmx",
    "lcf",
    "мм",
    "mm",
)

_MULTI_NUMBER_CELL_RE = re.compile(r"^\d{2,4}\s+\d{2,4}$")
_BARE_NUMBER_RE = re.compile(r"^\d{1,4}$")

#: TOC-gate threshold for the toc_scramble heuristic.
TOC_BULLET_LINES_MIN = 3
#: Scramble-signature thresholds for the toc_scramble heuristic.
SCRAMBLE_MULTI_NUMBER_CELLS_MIN = 2
SCRAMBLE_BARE_NUMBER_LINES_MIN = 3

_SEPARATOR_RE = re.compile(r"^\|?[\s:|-]+\|?$")


@dataclass
class PipeTable:
    """A Markdown pipe table parsed from a page.

    Attributes
    ----------
    header : list[str]
        Header cells (column names as printed).
    rows : list[list[str]]
        Body rows; each row is a list of cell strings.
    start_line : int
        0-based index of the header line within the page text.
    index : int
        0-based ordinal of the table among the page's tables.
    """

    header: list[str]
    rows: list[list[str]]
    start_line: int
    index: int


def is_table_line(line: str) -> bool:
    """Check whether a line belongs to a Markdown pipe table.

    Parameters
    ----------
    line : str
        The line to check.

    Returns
    -------
    bool
        True when the stripped line starts with ``|``.
    """
    return line.strip().startswith("|")


def split_row(line: str) -> list[str]:
    """Split a pipe-table line into stripped cells.

    Parameters
    ----------
    line : str
        A pipe-table row line.

    Returns
    -------
    list[str]
        The cell strings, without the outer pipes.
    """
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_separator(line: str) -> bool:
    """Check whether a line is a pipe-table separator row.

    Parameters
    ----------
    line : str
        The line to check.

    Returns
    -------
    bool
        True for lines like ``|---|---|``.
    """
    return bool(_SEPARATOR_RE.match(line.strip()))


def find_tables(text: str) -> list[PipeTable]:
    """Find and parse all pipe tables of a Markdown page.

    A table is a header line, a separator line, and the consecutive
    table lines after them. Lines between tables are left to the
    surrounding context.

    Parameters
    ----------
    text : str
        The full page text.

    Returns
    -------
    list[PipeTable]
        The parsed tables in page order (possibly empty).
    """
    lines = text.splitlines()
    tables: list[PipeTable] = []
    i = 0
    while i < len(lines) - 1:
        if is_table_line(lines[i]) and _is_separator(lines[i + 1]):
            header = split_row(lines[i])
            rows: list[list[str]] = []
            j = i + 2
            while j < len(lines) and is_table_line(lines[j]):
                rows.append(split_row(lines[j]))
                j += 1
            tables.append(
                PipeTable(
                    header=header,
                    rows=rows,
                    start_line=i,
                    index=len(tables),
                )
            )
            i = j
        else:
            i += 1
    logger.debug("find_tables: found %d table(s)", len(tables))
    return tables


def strip_tables(text: str) -> str:
    """Remove pipe-table lines from a page, keeping the text context.

    Parameters
    ----------
    text : str
        The full page text.

    Returns
    -------
    str
        The page text without any table lines.
    """
    return "\n".join(
        line for line in text.splitlines() if not is_table_line(line)
    )


def digit_density(text: str) -> float:
    """Compute the share of digit characters in a text.

    Parameters
    ----------
    text : str
        The text to measure.

    Returns
    -------
    float
        Digits / non-whitespace characters, 0.0 for an empty text.
    """
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    return sum(c.isdigit() for c in chars) / len(chars)


def max_cell_len(table: PipeTable) -> int:
    """Compute the length of the longest cell of a table.

    Parameters
    ----------
    table : PipeTable
        The table to measure.

    Returns
    -------
    int
        The longest cell length in characters (0 for an empty table).
    """
    cells = [cell for row in [table.header, *table.rows] for cell in row]
    return max((len(cell) for cell in cells), default=0)


def is_collapsed_table(
    table: PipeTable,
    min_cell_len: int = COLLAPSED_MIN_CELL_LEN,
    min_density: float = MIN_DIGIT_DENSITY,
) -> bool:
    """Check whether a table collapsed into one giant cell.

    The signature: a single column, a very long cell, and a digit-dense
    cell body (the whole original table glued together).

    Parameters
    ----------
    table : PipeTable
        The table to check.
    min_cell_len : int
        Minimum length of the giant cell.
    min_density : float
        Minimum digit share inside the cell.

    Returns
    -------
    bool
        True when the table looks collapsed.
    """
    if len(table.header) != 1 or max_cell_len(table) < min_cell_len:
        return False
    body = " ".join(cell for row in [table.header, *table.rows] for cell in row)
    return digit_density(body) >= min_density


def find_code_column(table: PipeTable) -> int | None:
    """Find the order-code column of a table by header keywords.

    Multi-level headers may duplicate the keyword into several columns
    (e.g. an empty ``Код для заказа`` next to ``Размеры (мм) - Код для
    заказа``); the column with the lowest empty-cell rate wins.

    Parameters
    ----------
    table : PipeTable
        The table to inspect.

    Returns
    -------
    int | None
        The 0-based column index, or None when no header cell matches
        :data:`CODE_HEADER_KEYWORDS`.
    """
    candidates = [
        idx
        for idx, cell in enumerate(table.header)
        if any(keyword in cell.lower() for keyword in CODE_HEADER_KEYWORDS)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda idx: empty_rate(table, idx))


def _is_header_repeat(table: PipeTable, row: list[str]) -> bool:
    """Check whether a body row repeats the table header.

    Multi-section tables repeat their header as a body row; such rows
    must not skew column statistics.

    Parameters
    ----------
    table : PipeTable
        The table the row belongs to.
    row : list[str]
        The body row to check.

    Returns
    -------
    bool
        True when the row's cells equal the header cells.
    """
    return row == table.header


def _column_values(table: PipeTable, column: int) -> list[str]:
    """Collect the non-missing cell values of a column.

    Rows that repeat the header (multi-section tables) are skipped, as
    are cells repeating the column's own header cell.

    Parameters
    ----------
    table : PipeTable
        The table to read.
    column : int
        The 0-based column index.

    Returns
    -------
    list[str]
        The cell values of rows that have the column.
    """
    return [
        row[column]
        for row in table.rows
        if len(row) > column
        and not _is_header_repeat(table, row)
        and row[column] != table.header[column]
    ]


def trailing_dash_rate(table: PipeTable, column: int) -> float:
    """Compute the share of column values ending with a dash.

    Parameters
    ----------
    table : PipeTable
        The table to measure.
    column : int
        The 0-based order-code column index.

    Returns
    -------
    float
        Dashed values / non-empty values (0.0 when there are none).
    """
    values = [v for v in _column_values(table, column) if v]
    if not values:
        return 0.0
    return sum(v.rstrip().endswith("-") for v in values) / len(values)


def empty_rate(table: PipeTable, column: int) -> float:
    """Compute the share of empty cells in a column.

    Parameters
    ----------
    table : PipeTable
        The table to measure.
    column : int
        The 0-based column index.

    Returns
    -------
    float
        Empty cells / rows that have the column.
    """
    values = _column_values(table, column)
    if not values:
        return 0.0
    return sum(not v for v in values) / len(values)


def row_width_mismatches(table: PipeTable) -> int:
    """Count rows whose cell count differs from the header's.

    Parameters
    ----------
    table : PipeTable
        The table to check.

    Returns
    -------
    int
        The number of mismatched rows.
    """
    return sum(len(row) != len(table.header) for row in table.rows)


def shape_skeleton(value: str) -> str:
    """Reduce a value to its shape skeleton for family comparison.

    Letters become ``A``, digits become ``9``, everything else is kept,
    so ``PM81-31-02040`` becomes ``AA99-99-99999``.

    Parameters
    ----------
    value : str
        The cell value.

    Returns
    -------
    str
        The skeleton string.
    """
    return "".join(
        "A" if c.isalpha() else "9" if c.isdigit() else c for c in value
    )


def shape_outliers(table: PipeTable, column: int) -> list[int]:
    """Find rows deviating from the column's modal shape skeleton.

    The modal skeleton is the most frequent one (required share ≥ 80%
    so mixed code families do not count); an outlier is a row whose
    skeleton differs and which is dramatically shorter (≤ 70% of the
    modal skeleton length — a truncation signature like ``PM81-31-``
    among full ``PM81-31-02040`` codes).

    Parameters
    ----------
    table : PipeTable
        The table to check.
    column : int
        The 0-based order-code column index.

    Returns
    -------
    list[int]
        The 0-based indices in the filtered sequence of non-empty column
        values (empty when the column is homogeneous or has too few
        values). These are not necessarily indices into ``table.rows``.
    """
    values = [v for v in _column_values(table, column) if v]
    if len(values) < 3:
        return []
    skeletons = [shape_skeleton(v) for v in values]
    modal = max(set(skeletons), key=skeletons.count)
    if skeletons.count(modal) < 0.8 * len(skeletons):
        return []
    return [
        idx
        for idx, (value, skeleton) in enumerate(zip(values, skeletons))
        if skeleton != modal and len(value) <= 0.7 * len(modal)
    ]


#: Pre-compiled matchers: word boundaries for short ASCII codes
#: (``din``, ``lu``, ``mm`` … must not match inside words), plain
#: substring for everything else.
def _compile_keyword(keyword: str) -> re.Pattern[str]:
    """Compile one catalog keyword into a matching pattern.

    Parameters
    ----------
    keyword : str
        The keyword (lowercase).

    Returns
    -------
    re.Pattern[str]
        Word-boundary pattern for short ASCII codes, substring pattern
        otherwise.
    """
    if keyword.isascii() and len(keyword) <= 4:
        return re.compile(rf"\b{re.escape(keyword)}\b")
    return re.compile(re.escape(keyword))


_KEYWORD_PATTERNS = [_compile_keyword(k) for k in CATALOG_KEYWORDS]


def keyword_hits(text: str) -> int:
    """Count distinct catalog keywords present in a text.

    Parameters
    ----------
    text : str
        The page text.

    Returns
    -------
    int
        The number of distinct :data:`CATALOG_KEYWORDS` found.
    """
    lowered = text.lower()
    return sum(bool(p.search(lowered)) for p in _KEYWORD_PATTERNS)


def _bullet_lines_without_digits(text: str) -> int:
    """Count ``●``-terminated lines containing no digits.

    TOC section titles detached from their page numbers leave such
    lines; product pages do not produce them.

    Parameters
    ----------
    text : str
        The page text.

    Returns
    -------
    int
        The number of digit-less ``●``-lines.
    """
    return sum(
        (line := raw.strip()).endswith("●")
        and not any(c.isdigit() for c in line)
        for raw in text.splitlines()
    )


def _toc_gate(text: str, bullet_min: int = TOC_BULLET_LINES_MIN) -> bool:
    """Check whether a page looks like a table of contents / structure.

    The gate: a TOC heading stem, or several ``●``-terminated titles
    without digits (series/grade codes on product pages deliberately
    do NOT open the gate — they match the series-code pattern too).

    Parameters
    ----------
    text : str
        The page text.
    bullet_min : int
        Minimum digit-less ``●``-lines opening the gate.

    Returns
    -------
    bool
        True when the page looks structural rather than a product page.
    """
    for line in text.splitlines():
        lowered = line.strip().lower()
        if lowered.startswith("#") and (
            "содержан" in lowered or "оглавлен" in lowered
        ):
            return True
    return _bullet_lines_without_digits(text) >= bullet_min


def toc_scramble(
    text: str,
    tables: list[PipeTable],
    bullet_min: int = TOC_BULLET_LINES_MIN,
    multi_min: int = SCRAMBLE_MULTI_NUMBER_CELLS_MIN,
    bare_min: int = SCRAMBLE_BARE_NUMBER_LINES_MIN,
) -> bool:
    """Check whether a TOC-like page got column-scrambled.

    A 2–3-column table of contents read in the wrong order leaves
    signatures: cells gluing two page numbers (``038 084``), page
    numbers dumped as bare-number lines, or ``●``-terminated section
    titles detached from their page numbers. Fires only when the TOC
    gate also holds; goes through the judge confirm, as do most triggers
    except manual lists, collapsed tables and sparse tables.

    Parameters
    ----------
    text : str
        The page text.
    tables : list[PipeTable]
        The page's parsed tables.
    bullet_min : int
        Minimum digit-less ``●``-lines (gate and standalone signal).
    multi_min : int
        Minimum cells gluing two numbers.
    bare_min : int
        Minimum bare-number lines.

    Returns
    -------
    bool
        True when the page looks like a scrambled TOC.
    """
    if not _toc_gate(text, bullet_min):
        return False
    if _bullet_lines_without_digits(text) >= bullet_min:
        return True
    multi_number_cells = sum(
        bool(_MULTI_NUMBER_CELL_RE.match(cell))
        for table in tables
        for row in table.rows
        for cell in row
    )
    if multi_number_cells >= multi_min:
        return True
    lines = [line.strip() for line in text.splitlines()]
    bare_numbers = sum(bool(_BARE_NUMBER_RE.match(line)) for line in lines)
    return bare_numbers >= bare_min


def multi_code_cell(table: PipeTable, column: int) -> bool:
    """Check whether the order-code column contains multi-code cells.

    A rowspan group glued by conversion produces cells like
    ``TT-NR200.060.R005 TT-NR200.060.R010``. The heuristic checks that a
    cell has at least two whitespace-separated parts and that their
    shape skeletons equal one another; it does not compare them with a
    modal skeleton of the column or validate them as order codes.

    Parameters
    ----------
    table : PipeTable
        The table to check.
    column : int
        The 0-based order-code column index.

    Returns
    -------
    bool
        True when at least one cell contains two or more parts with the
        same shape skeleton.
    """
    values = [v for v in _column_values(table, column) if v]
    for value in values:
        parts = value.split()
        if len(parts) >= 2:
            skeletons = [shape_skeleton(p) for p in parts]
            # All parts should share the same shape (same code family)
            if len(set(skeletons)) == 1:
                return True
    return False


def multi_value_cell(table: PipeTable, min_rows: int = 2) -> bool:
    """Check whether a column has multiple rows with multi-number cells.

    Cells like ``0.1 0.05`` or ``20 22`` in the same column indicate
    rowspan values that should have been split. Legitimate
    multi-applicability rows (one code, several sizes) also match —
    the text-confirm step is the precision filter for this trigger.

    Parameters
    ----------
    table : PipeTable
        The table to check.
    min_rows : int
        Minimum number of rows with multi-number cells to trigger.

    Returns
    -------
    bool
        True when at least ``min_rows`` rows contain multi-number cells
        in the same column.
    """
    for col_idx in range(len(table.header)):
        count = 0
        for row in table.rows:
            if len(row) <= col_idx:
                continue
            cell = row[col_idx].strip()
            # Pattern: two or more numbers separated by whitespace
            if _MULTI_VALUE_RE.match(cell):
                count += 1
        if count >= min_rows:
            return True
    return False


def sparse_table(table: PipeTable, empty_rate_min: float = 0.3) -> bool:
    """Check whether a table is suspiciously sparse.

    A table (≥5 rows) with many empty cells AND at least one fully-empty
    column suggests image-glyph markers (○/●/√) that were not
    transcribed. The fully-empty-column condition is the measured
    precision filter: plain ≥30% emptiness also hits healthy
    coating-availability tables with sparse ● blocks.

    Parameters
    ----------
    table : PipeTable
        The table to check.
    empty_rate_min : float
        Minimum share of empty cells to trigger.

    Returns
    -------
    bool
        True when the table is sparse and has a fully-empty column.
    """
    if len(table.rows) < 5:
        return False
    total_cells = len(table.rows) * len(table.header)
    if total_cells == 0:
        return False
    empty_count = sum(
        1 for row in table.rows for cell in row if not cell.strip()
    )
    if empty_count / total_cells < empty_rate_min:
        return False
    # Check for fully-empty columns
    for col_idx in range(len(table.header)):
        column_values = [
            row[col_idx] for row in table.rows if len(row) > col_idx
        ]
        if column_values and all(not v.strip() for v in column_values):
            return True
    return False


#: Multi-value cell pattern: two or more numbers separated by whitespace.
_MULTI_VALUE_RE = re.compile(
    r"^\d+(?:[.,]\d+)?\s+\d+(?:[.,]\d+)?(?:\s+\d+(?:[.,]\d+)?)*$"
)


def analyze_page(
    text: str,
    thresholds: HeuristicsConfig | None = None,
) -> list[str]:
    """Run all structural heuristics over one Markdown page.

    Parameters
    ----------
    text : str
        The full page text.
    thresholds : HeuristicsConfig | None, optional
        Suspicion thresholds of the detector; None uses the defaults of
        ``HeuristicsConfig``, which match the module constants (the
        behavior the corpus was validated with).

    Returns
    -------
    list[str]
        Sorted unique trigger labels (empty for a healthy page):
        ``collapsed_table``, ``code_dash_rate``, ``code_empty``,
        ``shape_outlier``, ``row_width_mismatch``, ``vanished_table``,
        ``toc_scramble``, ``multi_code_cell``, ``multi_value_cell``,
        ``sparse_table``.
    """
    if thresholds is None:
        thresholds = HeuristicsConfig()
    triggers: set[str] = set()
    tables = find_tables(text)
    for table in tables:
        if is_collapsed_table(
            table,
            thresholds.collapsed_min_cell_len,
            thresholds.min_digit_density,
        ):
            triggers.add("collapsed_table")
        column = find_code_column(table)
        if column is not None:
            if (
                trailing_dash_rate(table, column)
                >= thresholds.code_dash_rate_min
            ):
                triggers.add("code_dash_rate")
            if empty_rate(table, column) > 0:
                triggers.add("code_empty")
            if shape_outliers(table, column):
                triggers.add("shape_outlier")
        if row_width_mismatches(table):
            triggers.add("row_width_mismatch")
    if (
        not tables
        and digit_density(text) >= thresholds.min_digit_density
        and keyword_hits(text) >= thresholds.page_keyword_hits_min
    ):
        triggers.add("vanished_table")
    if toc_scramble(
        text,
        tables,
        thresholds.toc_bullet_lines_min,
        thresholds.scramble_multi_number_cells_min,
        thresholds.scramble_bare_number_lines_min,
    ):
        triggers.add("toc_scramble")
    for table in tables:
        column = find_code_column(table)
        if column is not None and multi_code_cell(table, column):
            triggers.add("multi_code_cell")
        if multi_value_cell(table, thresholds.multi_value_rows_min):
            triggers.add("multi_value_cell")
        if sparse_table(table, thresholds.sparse_empty_rate):
            triggers.add("sparse_table")
    result = sorted(triggers)
    if result:
        logger.debug("analyze_page: triggers=%s", result)
    return result
