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
class JevJudgeConfig:
    """TypeSafe Jev decision-model judge settings (``judge.backend: jev``)."""

    model: str = "~typesafe/jev-latest"
    base_url: str = "https://routerai.ru/api"
    threshold: float = 0.5


@dataclass
class JudgeConfig:
    """Judge settings for conversion and repair verdicts.

    ``backend`` selects the implementation: ``chat`` (an OpenAI-compatible
    chat model called with structured output, configured by ``model``,
    ``temperature`` and ``max_tokens``) or ``jev`` (the TypeSafe Jev
    decision model configured by ``jev``). ``max_chars``, ``timeout`` and
    ``max_retries`` apply to both backends.
    """

    backend: str = "chat"
    model: str = MISSING
    temperature: float = 0.0
    max_chars: int = 10000
    max_tokens: int = 1024
    timeout: float = 120.0
    max_retries: int = 0
    jev: JevJudgeConfig = field(default_factory=JevJudgeConfig)


@dataclass
class VlmConfig:
    """Vision-language transcription settings (fallback and repair)."""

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
class HeuristicsConfig:
    """Suspicion thresholds of the repair detector.

    Defaults match the behavior the current corpus was validated with.
    """

    collapsed_min_cell_len: int = 500
    min_digit_density: float = 0.05
    code_dash_rate_min: float = 0.5
    page_keyword_hits_min: int = 2
    toc_bullet_lines_min: int = 3
    scramble_multi_number_cells_min: int = 2
    scramble_bare_number_lines_min: int = 3
    multi_value_rows_min: int = 2
    sparse_empty_rate: float = 0.3


@dataclass
class RepairConfig:
    """Broken-page repair pass settings."""

    backup_dir: str = "data/interim/repair_backup"
    confirm_with_llm: bool = True
    heuristics: HeuristicsConfig = field(default_factory=HeuristicsConfig)


@dataclass
class PdfParserConfig:
    """PDF -> Markdown stage.

    Consumed by ``aipdf2md convert`` and ``aipdf2md repair``.
    """

    input_dir: str = "./data/raw"
    output_dir: str = "./data/processed/markdown"
    checkpoint: str = "data/interim/checkpoints.sqlite"
    judge: JudgeConfig = field(default_factory=JudgeConfig)
    vlm: VlmConfig = field(default_factory=VlmConfig)
    ocr: OcrConfig = field(default_factory=OcrConfig)
    repair: RepairConfig = field(default_factory=RepairConfig)


@dataclass
class CardsConfig:
    """Catalog-card building settings."""

    max_context_chars: int = 60000


@dataclass
class ExtractParamsConfig:
    """Per-table extraction settings (chunking, context, parallelism)."""

    max_rows_per_call: int = 60
    max_context_chars: int = 12000
    concurrency: int = 1


@dataclass
class JsonExtractorConfig:
    """Markdown -> JSON stage.

    Consumed by ``aipdf2md cards``, ``aipdf2md extract``, and
    ``aipdf2md validate``.
    """

    input_dir: str = "./data/processed/markdown"
    output_dir: str = "./data/processed/json"
    checkpoint: str = "data/interim/json_extractor.sqlite"
    model: str = MISSING
    temperature: float = 0.0
    max_tokens: int = 32768
    timeout: float = 120.0
    max_retries: int = 0
    cards: CardsConfig = field(default_factory=CardsConfig)
    extract: ExtractParamsConfig = field(default_factory=ExtractParamsConfig)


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
    pdf_parser: PdfParserConfig = field(default_factory=PdfParserConfig)
    json_extractor: JsonExtractorConfig = field(
        default_factory=JsonExtractorConfig
    )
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
    env_path : str | Path, optional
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
    checked here rather than at first use. ``pdf_parser.judge.model`` is
    required only when ``pdf_parser.judge.backend`` is ``chat``; the
    backend name and the Jev threshold range are validated here as well.

    Parameters
    ----------
    config_path : str | Path, optional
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
        If a mandatory key (``pdf_parser.judge.model`` for the ``chat``
        judge backend, ``pdf_parser.vlm.model``, ``json_extractor.model``)
        is missing, ``pdf_parser.judge.backend`` is not ``chat`` or
        ``jev``, or ``pdf_parser.judge.jev.threshold`` is outside [0, 1].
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
    judge_cfg = cfg.pdf_parser.judge
    backend = str(judge_cfg.backend)
    if backend not in ("chat", "jev"):
        raise ValueError(
            f"Invalid pdf_parser.judge.backend in {path}: {backend!r} "
            "(expected 'chat' or 'jev')."
        )
    threshold = float(judge_cfg.jev.threshold)
    if not 0.0 <= threshold <= 1.0:
        raise ValueError(
            f"Invalid pdf_parser.judge.jev.threshold in {path}: "
            f"{threshold} (expected a value in [0, 1])."
        )
    required = [
        ("pdf_parser.vlm.model", cfg.pdf_parser.vlm),
        ("json_extractor.model", cfg.json_extractor),
    ]
    if backend == "chat":
        required.insert(0, ("pdf_parser.judge.model", judge_cfg))
    missing = [
        dotted
        for dotted, section in required
        if OmegaConf.is_missing(section, "model")
    ]
    if missing:
        raise ValueError(
            f"Mandatory config keys missing in {path}: {', '.join(missing)}."
        )
    return cfg
