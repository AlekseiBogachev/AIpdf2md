"""Path rules of the ``data/`` layout shared by all pipeline stages.

A catalog is an immediate subdirectory of the Markdown directory named
like the source PDF stem (``<markdown_dir>/<catalog>/page_NNN.md``).
Its JSON artifacts live together under ``<json_dir>/<catalog>/``:
``card.json``, ``records.jsonl``, ``pages.jsonl`` and
``failures.jsonl``. Keeping these rules in one module guarantees that
catalog ids, ``--catalog`` selection and artifact paths stay
consistent across stages.
"""

from pathlib import Path

#: File name of the catalog card inside a catalog's JSON directory.
CARD_FILE_NAME = "card.json"

#: File name of the extracted records inside a catalog's JSON directory.
RECORDS_FILE_NAME = "records.jsonl"

#: File name of the per-page extraction audit inside a catalog's JSON
#: directory.
AUDIT_FILE_NAME = "pages.jsonl"

#: File name of the failed-call log inside a catalog's JSON directory.
FAILURES_FILE_NAME = "failures.jsonl"


def select_catalogs(
    markdown_dir: str | Path,
    name_filter: str | None = None,
) -> list[tuple[str, Path]]:
    """Enumerate the converted catalogs of a Markdown directory.

    Only immediate subdirectories are catalogs: plain ``.md`` files
    written by single-file ``convert`` runs are ignored.

    Parameters
    ----------
    markdown_dir : str | Path
        Directory holding the ``<catalog>/page_NNN.md`` directories.
    name_filter : str | None, optional
        Restrict the result to one catalog name (exact match); None
        selects every catalog.

    Returns
    -------
    list[tuple[str, Path]]
        ``(catalog, pages_dir)`` pairs sorted by catalog name.
    """
    root = Path(markdown_dir)
    if not root.is_dir():
        return []
    catalogs = []
    for pages_dir in sorted(root.iterdir()):
        if not pages_dir.is_dir():
            continue
        if name_filter is not None and pages_dir.name != name_filter:
            continue
        catalogs.append((pages_dir.name, pages_dir))
    return catalogs


def catalog_json_dir(json_dir: str | Path, catalog: str) -> Path:
    """Build the JSON artifact directory of a catalog.

    Parameters
    ----------
    json_dir : str | Path
        Root directory of the JSON stage outputs.
    catalog : str
        Catalog id (Markdown directory name).

    Returns
    -------
    Path
        ``<json_dir>/<catalog>``.
    """
    return Path(json_dir) / catalog


def card_path(json_dir: str | Path, catalog: str) -> Path:
    """Build the catalog card file path.

    Parameters
    ----------
    json_dir : str | Path
        Root directory of the JSON stage outputs.
    catalog : str
        Catalog id (Markdown directory name).

    Returns
    -------
    Path
        ``<json_dir>/<catalog>/card.json``.
    """
    return catalog_json_dir(json_dir, catalog) / CARD_FILE_NAME


def records_path(json_dir: str | Path, catalog: str) -> Path:
    """Build the extracted-records file path.

    Parameters
    ----------
    json_dir : str | Path
        Root directory of the JSON stage outputs.
    catalog : str
        Catalog id (Markdown directory name).

    Returns
    -------
    Path
        ``<json_dir>/<catalog>/records.jsonl``.
    """
    return catalog_json_dir(json_dir, catalog) / RECORDS_FILE_NAME


def audit_path(json_dir: str | Path, catalog: str) -> Path:
    """Build the per-page extraction audit file path.

    Parameters
    ----------
    json_dir : str | Path
        Root directory of the JSON stage outputs.
    catalog : str
        Catalog id (Markdown directory name).

    Returns
    -------
    Path
        ``<json_dir>/<catalog>/pages.jsonl``.
    """
    return catalog_json_dir(json_dir, catalog) / AUDIT_FILE_NAME


def failures_path(json_dir: str | Path, catalog: str) -> Path:
    """Build the failed-call log file path.

    Parameters
    ----------
    json_dir : str | Path
        Root directory of the JSON stage outputs.
    catalog : str
        Catalog id (Markdown directory name).

    Returns
    -------
    Path
        ``<json_dir>/<catalog>/failures.jsonl``.
    """
    return catalog_json_dir(json_dir, catalog) / FAILURES_FILE_NAME


def catalog_pdf_path(raw_dir: str | Path, catalog: str) -> Path:
    """Build the source PDF path of a catalog.

    Parameters
    ----------
    raw_dir : str | Path
        Directory holding the source PDFs.
    catalog : str
        Catalog id (PDF stem).

    Returns
    -------
    Path
        ``<raw_dir>/<catalog>.pdf``; existence is checked by the caller.
    """
    return Path(raw_dir) / f"{catalog}.pdf"
