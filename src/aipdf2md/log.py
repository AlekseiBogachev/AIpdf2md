"""Logging setup for AIpdf2md.

Follows the pattern used in the CaloricContent project: a timestamped log
file under ``logs/`` with rotation, plus a console handler. The console
handler is set to WARNING so it does not interfere with the tqdm progress
bar; user-facing status narration is emitted separately via ``tqdm.write``.
"""

import logging
import logging.handlers
import sys
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def setup_logging(
    level: str = "INFO",
    log_dir: str | Path = "logs",
    logger_name: str = "aipdf2md",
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
        maxBytes=10 * 2**20,
        backupCount=5,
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
