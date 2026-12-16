"""Logging setup and conversion statistics for AIpdf2md.

Each run writes a timestamped rotating log file under ``logs/`` and a
console handler. The console handler is set to WARNING so it does not
interfere with the tqdm progress bar; user-facing status narration is
emitted separately via ``tqdm.write``. Per-page recognition statistics
accumulate in ``logs/conversion_stats.csv``.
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
    "llm_model",
    "vlm_model",
    "page",
    "method",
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


def log_page_stat(
    log_dir: str | Path,
    file: str,
    llm_model: str,
    vlm_model: str,
    page: int,
    method: str,
) -> Path:
    """Append one page conversion record to the cumulative CSV statistics.

    The statistics file ``conversion_stats.csv`` lives in the log directory
    and accumulates rows across runs; the header is written once when the
    file is created. The completion timestamp uses the same format as the
    ``logging`` module's default ``asctime`` (e.g. ``2026-12-13
    01:34:53,181``).

    Parameters
    ----------
    log_dir : str | Path
        Directory holding the statistics file. Created if missing.
    file : str
        Name of the PDF file being processed.
    llm_model : str
        Name of the LLM (quality judge) from ``config.yaml``.
    vlm_model : str
        Name of the vision-language model from ``config.yaml``.
    page : int
        Absolute 1-based page number, as shown in the log.
    method : str
        Canonical recognition method the page finished with: ``parsing``,
        ``ocr``, ``vlm`` or ``failed`` (no method produced an acceptable
        result).

    Returns
    -------
    Path
        The path of the statistics CSV file.
    """
    stats_path = Path(log_dir) / STATS_FILENAME
    stats_path.parent.mkdir(exist_ok=True, parents=True)
    finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    write_header = not stats_path.is_file()
    with stats_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if write_header:
            writer.writerow(STATS_HEADER)
        writer.writerow([file, llm_model, vlm_model, page, method, finished_at])
    logger.info(
        "stats: %s page %d recognized via %s at %s",
        file,
        page,
        method,
        finished_at,
    )
    return stats_path
