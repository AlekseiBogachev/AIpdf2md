"""Logging setup and conversion statistics for AIpdf2md.

Each run writes a timestamped rotating log file under ``logs/`` and a
console handler. The console handler is set to WARNING so it does not
interfere with the tqdm progress bar; user-facing status narration is
emitted separately via ``tqdm.write``. Per-page recognition statistics
accumulate in ``logs/conversion_stats.csv``, including the judge
backend, model, and — for the Jev backend — the ``noul`` probability and
the threshold that produced the verdict. A statistics file written with
an older column set is archived next to it as
``conversion_stats.legacy-<timestamp>.csv`` before a fresh file with the
current header is started.
"""

import csv
import logging
import logging.handlers
import sys
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

STATS_FILENAME = "conversion_stats.csv"
STATS_HEADER = [
    "file",
    "judge_backend",
    "judge_model",
    "vlm_model",
    "page",
    "method",
    "judge_probability",
    "judge_threshold",
    "finished_at",
]


def setup_logging(
    level: str = "INFO",
    log_dir: str | Path = "logs",
    logger_name: str = "aipdf2md",
    max_bytes: int = 10 * 2**20,
    backup_count: int = 5,
) -> Path:
    """Configure root logging to a timestamped file and the console.

    Parameters
    ----------
    level : str, optional
        Logging level name (e.g. ``"INFO"``, ``"DEBUG"``).
    log_dir : str | Path, optional
        Directory for log files. Created if missing.
    logger_name : str, optional
        Name suffix used in the log file name.
    max_bytes : int, optional
        Log file rotation threshold in bytes (default: 10 MiB).
    backup_count : int, optional
        Number of rotated log files to keep.

    Returns
    -------
    Path
        The path of the created log file.
    """
    logs_dir = Path(log_dir)
    logs_dir.mkdir(exist_ok=True, parents=True)

    timestamp = datetime.now().strftime("%Y_%m_%dT%H_%M_%S")
    logs_file_path = logs_dir / f"{timestamp}-{logger_name}.log"

    log_level = getattr(logging, level.upper(), logging.INFO)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.WARNING)
    file_handler = logging.handlers.RotatingFileHandler(
        logs_file_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[console, file_handler],
        force=True,
    )

    logger.info("Configured logging to %s.", logs_file_path)
    return logs_file_path


def _archive_legacy_stats(stats_path: Path) -> None:
    """Archive a statistics file whose header differs from the schema.

    A file written by an older version (for example with the previous
    ``llm_model`` column) is renamed to
    ``<stem>.legacy-<timestamp>.csv`` so old rows never mix with the
    current header.

    Parameters
    ----------
    stats_path : Path
        The cumulative statistics CSV path.
    """
    if not stats_path.is_file():
        return
    with stats_path.open(newline="", encoding="utf-8") as fh:
        first_line = fh.readline().rstrip("\r\n")
    if first_line == ",".join(STATS_HEADER):
        return
    stamp = datetime.now().strftime("%Y_%m_%dT%H_%M_%S")
    legacy_path = stats_path.with_name(f"{stats_path.stem}.legacy-{stamp}.csv")
    stats_path.replace(legacy_path)
    logger.info("archived legacy stats file to %s", legacy_path)


def log_page_stat(
    log_dir: str | Path,
    file: str,
    judge_backend: str,
    judge_model: str,
    vlm_model: str,
    page: int,
    method: str,
    judge_probability: float | None = None,
    judge_threshold: float | None = None,
) -> Path:
    """Append one page conversion record to the cumulative CSV statistics.

    The statistics file ``conversion_stats.csv`` lives in the log directory
    and accumulates rows across runs; the header is written once when the
    file is created. If an existing file has a different header (written
    by an older version of the workflow), it is archived as
    ``conversion_stats.legacy-<timestamp>.csv`` and a fresh file with the
    current header is started. The completion timestamp uses the same
    format as the ``logging`` module's default ``asctime`` (e.g.
    ``2026-12-13 01:34:53,181``).

    Parameters
    ----------
    log_dir : str | Path
        Directory holding the statistics file. Created if missing.
    file : str
        Name of the PDF file being processed.
    judge_backend : str
        Active judge backend from ``pdf_parser.judge.backend``
        (``chat`` or ``jev``).
    judge_model : str
        Model that produced the page's verdict: ``pdf_parser.judge.model``
        for ``chat``, the pinned response snapshot for a successful
        ``jev`` call, or the configured Jev alias after a failed call.
    vlm_model : str
        Name of the vision-language model from ``config.yaml``.
    page : int
        Absolute 1-based page number, as shown in the log.
    method : str
        Canonical recognition method the page finished with: ``parsing``,
        ``ocr``, ``vlm`` or ``failed`` (no method produced an acceptable
        result).
    judge_probability : float | None, optional
        Jev ``noul`` probability of the last judge decision for the page;
        ``None`` (empty CSV cell) for the ``chat`` backend or a failed
        call.
    judge_threshold : float | None, optional
        Jev threshold the decision used
        (``pdf_parser.judge.jev.threshold``); ``None`` for the ``chat``
        backend.

    Returns
    -------
    Path
        The path of the statistics CSV file.
    """
    stats_path = Path(log_dir) / STATS_FILENAME
    stats_path.parent.mkdir(exist_ok=True, parents=True)
    finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    _archive_legacy_stats(stats_path)
    write_header = not stats_path.is_file()
    with stats_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if write_header:
            writer.writerow(STATS_HEADER)
        writer.writerow(
            [
                file,
                judge_backend,
                judge_model,
                vlm_model,
                page,
                method,
                judge_probability,
                judge_threshold,
                finished_at,
            ]
        )
    logger.info(
        "stats: %s page %d recognized via %s at %s",
        file,
        page,
        method,
        finished_at,
    )
    return stats_path
