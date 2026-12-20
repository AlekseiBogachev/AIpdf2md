"""Catalog cards: per-catalog structured context for the extraction.

A catalog card (:class:`~aipdf2md.json_extractor.schema.CatalogCard`)
summarizes the facts a product page never repeats: manufacturer, the
series map (series code -> tool type, operation, standard, material,
page range), the parameter-units legend and the workpiece-material
conventions. Cards are built once per catalog by ``aipdf2md cards``
(title + table-of-contents + legend pages, one structured-output LLM
call) and written to
``<json_extractor.output_dir>/<catalog>.card.json``,
where they can be reviewed and hand-edited before the extraction run.
The extraction pipeline reads existing cards and lazily builds missing
ones with :func:`build_card` — this module is the single source of
card-building logic.
"""

import logging
import re
from pathlib import Path

from langchain_openai import ChatOpenAI
from omegaconf import DictConfig
from tqdm import tqdm

from aipdf2md.config import load_config, load_env
from aipdf2md.json_extractor.prompts import CARD_PROMPT
from aipdf2md.json_extractor.schema import CatalogCard
from aipdf2md.log import setup_logging
from aipdf2md.pdf_parser.pipeline import truncate_excerpt

logger = logging.getLogger(__name__)

_PAGE_FILE_RE = re.compile(r"page_(\d+)\.md$")

#: Heading stems (case-insensitive) of table-of-contents / legend
#: pages; a stem counts only inside a Markdown heading line, so product
#: tables with an "Обозначение" column do not match.
CARD_HEADING_MARKERS = (
    "содержан",
    "оглавлен",
    "contents",
    "номенклатур",
    "обозначени",
    "описание серий",
)

#: Free-text phrases of legend pages (matched anywhere in the page).
CARD_TEXT_MARKERS = ("обрабатываемых материалов",)

#: Cap on pages sent to the card-building call.
CARD_MAX_PAGES = 12

#: Title pages are always included (first N page numbers).
CARD_TITLE_PAGES = 3

#: Closing pages are always included (last N page numbers): legends
#: and designation systems also live at the end of catalogs.
CARD_TAIL_PAGES = 4

#: Canonical manufacturer brands (case-insensitive lookup).
KNOWN_BRANDS = {"gesac": "GESAC", "tactic": "TACTIC"}


def normalize_manufacturer(value: str | None, catalog: str) -> str | None:
    """Normalize the card's manufacturer to the canonical register.

    Parameters
    ----------
    value : str | None
        The manufacturer the model returned (may be null or oddly
        cased, e.g. ``"Tactic"``).
    catalog : str
        The catalog id (the directory name is the brand fallback).

    Returns
    -------
    str | None
        The canonical uppercase brand; the value as-is with a logged
        warning for unknown brands; the directory-derived brand when
        the model returned nothing; None when no brand is known.
    """
    if value is not None and value.strip():
        canonical = KNOWN_BRANDS.get(value.strip().lower())
        if canonical is not None:
            return canonical
        logger.warning(
            "unknown manufacturer brand in the card for %s: %r",
            catalog,
            value,
        )
        return value
    for key, brand in KNOWN_BRANDS.items():
        if key in catalog.lower():
            return brand
    return None


def _narrate(message: str) -> None:
    """Emit a user-facing status line and mirror it into the log.

    Parameters
    ----------
    message : str
        The status line to show and to log.
    """
    tqdm.write(message)
    logger.info(message)


def _warn(message: str) -> None:
    """Emit a user-facing warning and mirror it into the log.

    Parameters
    ----------
    message : str
        The warning to show and to log.
    """
    tqdm.write(f"WARNING: {message}")
    logger.warning(message)


def card_path(extraction_dir: str | Path, catalog: str) -> Path:
    """Build the card file path of a catalog.

    Parameters
    ----------
    extraction_dir : str | Path
        Directory holding the extraction outputs.
    catalog : str
        Catalog id (pages directory name).

    Returns
    -------
    Path
        ``<extraction_dir>/<catalog>.card.json``.
    """
    return Path(extraction_dir) / f"{catalog}.card.json"


def list_card_catalogs(
    processed_dir: str | Path,
    extraction_dir: str | Path,
    name_filter: str | None,
) -> list[dict]:
    """Build the catalog queue for card building.

    Parameters
    ----------
    processed_dir : str | Path
        Directory holding the ``<stem>_pages/`` page directories.
    extraction_dir : str | Path
        Directory holding the card files.
    name_filter : str | None
        Restrict the queue to one catalog name (with or without the
        ``_pages`` suffix); None selects every catalog.

    Returns
    -------
    list[dict]
        Catalog entries with ``name``, ``pages_dir`` and ``card_path``.
    """
    queue = []
    for pages_dir in sorted(Path(processed_dir).glob("*_pages")):
        if not pages_dir.is_dir():
            continue
        name = pages_dir.name
        if name_filter is not None and name_filter not in (
            name,
            name.removesuffix("_pages"),
        ):
            continue
        queue.append(
            {
                "name": name,
                "pages_dir": str(pages_dir),
                "card_path": str(card_path(extraction_dir, name)),
            }
        )
    logger.info("cards queue: %d catalog(s)", len(queue))
    return queue


def _page_number(page_file: Path) -> int | None:
    """Extract the page number from a ``page_<NNN>.md`` file name.

    Parameters
    ----------
    page_file : Path
        The page file.

    Returns
    -------
    int | None
        The 1-based page number, or None for other names.
    """
    match = _PAGE_FILE_RE.search(page_file.name)
    return int(match.group(1)) if match else None


def _is_card_page(text: str) -> bool:
    """Check whether a page is a table-of-contents / legend candidate.

    Heading stems count only inside Markdown heading lines; the
    free-text phrase counts anywhere.

    Parameters
    ----------
    text : str
        The page text.

    Returns
    -------
    bool
        True when the page carries a card marker.
    """
    lowered = text.lower()
    if any(marker in lowered for marker in CARD_TEXT_MARKERS):
        return True
    return any(
        line.lstrip().startswith("#")
        and any(marker in line.lower() for marker in CARD_HEADING_MARKERS)
        for line in text.splitlines()
    )


def find_card_pages(pages_dir: str | Path) -> list[int]:
    """Pick the pages a catalog card is built from.

    The first :data:`CARD_TITLE_PAGES` pages (title/about) and the last
    :data:`CARD_TAIL_PAGES` pages (closing legends) are always taken;
    pages with table-of-contents/legend markers are added in ascending
    order until the :data:`CARD_MAX_PAGES` cap.

    Parameters
    ----------
    pages_dir : str | Path
        Directory with ``page_<NNN>.md`` files.

    Returns
    -------
    list[int]
        Sorted unique page numbers.
    """
    numbered = sorted(
        (number, page_file)
        for page_file in Path(pages_dir).glob("page_*.md")
        if (number := _page_number(page_file)) is not None
    )
    picked = {number for number, _ in numbered[:CARD_TITLE_PAGES]}
    picked.update(number for number, _ in numbered[-CARD_TAIL_PAGES:])
    for number, page_file in numbered:
        if len(picked) >= CARD_MAX_PAGES:
            break
        if number in picked:
            continue
        if _is_card_page(page_file.read_text(encoding="utf-8")):
            picked.add(number)
    return sorted(picked)


def page_file_for(pages_dir: str | Path, page: int) -> Path | None:
    """Find the page file of one page number.

    Parameters
    ----------
    pages_dir : str | Path
        Directory with ``page_<NNN>.md`` files.
    page : int
        The 1-based page number.

    Returns
    -------
    Path | None
        The page file, or None when it does not exist.
    """
    for page_file in Path(pages_dir).glob(f"page_*{page}.md"):
        if _page_number(page_file) == page:
            return page_file
    return None


def collect_card_text(pages_dir: str | Path, pages: list[int]) -> list[str]:
    """Read the picked pages for the card prompt.

    Parameters
    ----------
    pages_dir : str | Path
        Directory with ``page_<NNN>.md`` files.
    pages : list[int]
        Page numbers to read (missing files are skipped).

    Returns
    -------
    list[str]
        The page texts, one entry per picked page.
    """
    parts = []
    for page in pages:
        page_file = page_file_for(pages_dir, page)
        if page_file is not None:
            parts.append(page_file.read_text(encoding="utf-8"))
    return parts


def truncate_card_text(page_texts: list[str], max_chars: int) -> str:
    """Bound the card prompt text, truncating every page fairly.

    The pages joined with blank lines are returned unchanged when they
    fit; otherwise each page is truncated to its fair share (head +
    tail), so no page is dropped entirely the way a global head+tail
    cut drops the middle pages.

    Parameters
    ----------
    page_texts : list[str]
        The picked page texts.
    max_chars : int
        Total character budget for the joined text.

    Returns
    -------
    str
        The (possibly truncated) joined prompt text.
    """
    if sum(len(text) for text in page_texts) <= max_chars:
        return "\n\n".join(page_texts)
    share = max(max_chars // len(page_texts), 200)
    return "\n\n".join(truncate_excerpt(text, share) for text in page_texts)


def build_card(
    catalog: str,
    pages_dir: str | Path,
    cfg: DictConfig,
) -> CatalogCard:
    """Build the catalog card with one structured-output LLM call.

    Parameters
    ----------
    catalog : str
        Catalog id (pages directory name); written into the card.
    pages_dir : str | Path
        Directory with the catalog's page files.
    cfg : DictConfig
        The configuration (``extract.*`` and ``provider.*`` sections).

    Returns
    -------
    CatalogCard
        The built card (``catalog`` and ``source_pages`` are set by
        code, not by the model).
    """
    pages = find_card_pages(pages_dir)
    text = truncate_card_text(
        collect_card_text(pages_dir, pages),
        int(cfg.json_extractor.cards.max_context_chars),
    )
    prompt = f"{CARD_PROMPT}\n\nCatalog directory: {catalog}\n---\n{text}\n---"
    logger.debug("card prompt for %s:\n%s", catalog, prompt)
    llm = ChatOpenAI(
        model=cfg.json_extractor.model,
        temperature=cfg.json_extractor.temperature,
        base_url=cfg.provider.base_url,
        max_tokens=cfg.json_extractor.max_tokens,
        timeout=cfg.json_extractor.timeout,
        max_retries=cfg.json_extractor.max_retries,
    ).with_structured_output(CatalogCard)
    card = llm.invoke(prompt)
    card.catalog = catalog
    card.source_pages = pages
    card.manufacturer = normalize_manufacturer(card.manufacturer, catalog)
    logger.info(
        "card for %s: manufacturer=%s, %d series",
        catalog,
        card.manufacturer,
        len(card.series_map),
    )
    return card


def save_card(card: CatalogCard, path: str | Path) -> Path:
    """Write a catalog card as JSON.

    Parameters
    ----------
    card : CatalogCard
        The card to write.
    path : str | Path
        Destination file (parents are created).

    Returns
    -------
    Path
        The written path.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(card.model_dump_json(indent=2) + "\n", encoding="utf-8")
    logger.info("card written to %s", target)
    return target


def load_card(path: str | Path) -> CatalogCard:
    """Read a catalog card from its JSON file.

    Parameters
    ----------
    path : str | Path
        The card file.

    Returns
    -------
    CatalogCard
        The parsed card.
    """
    return CatalogCard.model_validate_json(Path(path).read_text("utf-8"))


def run(
    catalog: str | None = None,
    force: bool = False,
    config_path: str | Path | None = None,
) -> str:
    """Build catalog cards for the converted catalogs.

    Existing cards are kept unless ``force`` is set; a failed build
    writes nothing and is reported (the extraction pipeline lazily
    rebuilds missing cards with the same builder).

    Parameters
    ----------
    catalog : str | None, optional
        Restrict the run to one catalog name (with or without the
        ``_pages`` suffix). None processes every catalog.
    force : bool, optional
        Rebuild cards that already exist.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.

    Returns
    -------
    str
        The run report.
    """
    load_env()
    cfg = load_config(config_path)
    setup_logging(
        cfg.logging.level,
        cfg.logging.dir,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
    )
    catalogs = list_card_catalogs(
        cfg.json_extractor.input_dir, cfg.json_extractor.output_dir, catalog
    )
    lines = []
    with tqdm(
        total=len(catalogs), desc="Building cards", unit="catalog"
    ) as bar:
        for entry in catalogs:
            name = entry["name"]
            path = Path(entry["card_path"])
            if path.exists() and not force:
                _narrate(f"{name} — card exists, skipped")
                lines.append(f"- `{name}` — card exists, skipped")
                bar.update(1)
                continue
            _narrate(f"{name} — building the card...")
            try:
                card = build_card(name, entry["pages_dir"], cfg)
            except Exception as exc:  # noqa: BLE001 - report and continue
                _warn(f"{name} — card build failed: {exc}")
                lines.append(f"- `{name}` — card build FAILED ({exc})")
                bar.update(1)
                continue
            save_card(card, path)
            lines.append(
                f"- `{name}` — card built from pages {card.source_pages}"
            )
            bar.update(1)
    report = "\n".join(["Catalog cards finished:", *lines])
    logger.info("cards run finished:\n%s", report)
    return report
