"""Configuration and environment loading for the AIpdf2md workflow."""

import logging
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from omegaconf import MISSING, DictConfig, OmegaConf

logger = logging.getLogger(__name__)


@dataclass
class ProviderConfig:
    """OpenAI-compatible provider shared by all LLM/VLM calls."""

    base_url: str = "https://openrouter.ai/api/v1"


@dataclass
class PathsConfig:
    """Data and checkpoint locations."""

    raw_dir: str = "./data/raw"
    processed_dir: str = "./data/processed"
    checkpoint: str = "data/interim/checkpoints.sqlite"
    repair_backup_dir: str = "data/interim/repair_backup"
    extraction_dir: str = "./data/processed/extraction"
    extraction_checkpoint: str = "data/interim/extraction.sqlite"


@dataclass
class JudgeConfig:
    """Quality-judge LLM settings (the only LLM in the pipeline)."""

    model: str = MISSING
    temperature: float = 0.0
    max_chars: int = 10000
    max_tokens: int = 1024
    timeout: float = 120.0
    max_retries: int = 0


@dataclass
class VlmConfig:
    """Vision-language fallback transcription settings."""

    model: str = MISSING
    temperature: float = 0.0
    max_tokens: int | None = 16384
    dpi: int = 200
    retries: int = 3


@dataclass
class OcrConfig:
    """Docling OCR settings."""

    dpi: int = 300


@dataclass
class RepairConfig:
    """Broken-page repair pass settings."""

    confirm_with_llm: bool = True


@dataclass
class ExtractConfig:
    """JSON extraction stage settings."""

    model: str = MISSING
    temperature: float = 0.0
    max_tokens: int = 16384
    timeout: float = 120.0
    max_retries: int = 0
    max_rows_per_call: int = 60
    max_context_chars: int = 12000
    card_max_context_chars: int = 60000


@dataclass
class LoggingConfig:
    """Log file settings."""

    level: str = "INFO"
    dir: str = "logs"
    max_bytes: int = 10 * 2**20
    backup_count: int = 5


@dataclass
class Config:
    """Root configuration schema for ``config.yaml``."""

    provider: ProviderConfig = field(default_factory=ProviderConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    judge: JudgeConfig = field(default_factory=JudgeConfig)
    vlm: VlmConfig = field(default_factory=VlmConfig)
    ocr: OcrConfig = field(default_factory=OcrConfig)
    repair: RepairConfig = field(default_factory=RepairConfig)
    extract: ExtractConfig = field(default_factory=ExtractConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)


def load_env(env_path: str | Path | None = None) -> Path | None:
    """Load environment variables from a .env file, overriding existing ones.

    Values from the .env file win over variables already set in the
    process environment (``override=True``). The file is looked up only at
    the explicit path or at ``./.env`` relative to the current working
    directory — no upward search is performed. A missing file is not an
    error: the environment may have been set up manually.

    Parameters
    ----------
    env_path : str | Path | None, optional
        Explicit path to the .env file. Defaults to ``./.env``.

    Returns
    -------
    Path | None
        The path of the loaded .env file, or None if it does not exist.
    """
    path = Path(env_path) if env_path is not None else Path(".env")
    if not path.is_file():
        logger.warning("No .env file found at %s; using the environment.", path)
        return None
    load_dotenv(path, override=True)
    logger.info("Loaded environment variables from %s (override=True).", path)
    return path


def load_config(config_path: str | Path | None = None) -> DictConfig:
    """Load the YAML configuration, validated against the schema.

    The file is looked up only at the explicit path or at ``./config.yaml``
    relative to the current working directory — no upward search is
    performed. The YAML is merged over the :class:`Config` schema, so any
    key may be omitted (schema defaults apply), an unknown key (e.g. a
    typo) fails immediately, and mandatory keys without defaults are
    checked here rather than at first use.

    Parameters
    ----------
    config_path : str | Path | None, optional
        Explicit path to the config file. Defaults to ``./config.yaml``.

    Returns
    -------
    DictConfig
        The parsed and validated configuration.

    Raises
    ------
    FileNotFoundError
        If the configuration file does not exist at the given path.
    ValueError
        If a mandatory key (``judge.model``, ``vlm.model``,
        ``extract.model``) is missing.
    omegaconf.errors.ConfigKeyError
        If the YAML contains a key that is not in the schema.
    """
    path = Path(config_path) if config_path is not None else Path("config.yaml")
    if not path.is_file():
        raise FileNotFoundError(
            f"Configuration file not found: {path}. Pass it explicitly "
            "with --config-path or run from the project root."
        )
    cfg = OmegaConf.merge(OmegaConf.structured(Config), OmegaConf.load(path))
    missing = [
        dotted
        for dotted, section in (
            ("judge.model", cfg.judge),
            ("vlm.model", cfg.vlm),
            ("extract.model", cfg.extract),
        )
        if OmegaConf.is_missing(section, "model")
    ]
    if missing:
        raise ValueError(
            f"Mandatory config keys missing in {path}: {', '.join(missing)}."
        )
    return cfg
