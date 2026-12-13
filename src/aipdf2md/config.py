"""Configuration and environment loading for the AIpdf2md agent."""

import logging
from pathlib import Path

from dotenv import load_dotenv
from omegaconf import DictConfig, OmegaConf

logger = logging.getLogger(__name__)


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
    """Load the YAML agent configuration.

    The file is looked up only at the explicit path or at ``./config.yaml``
    relative to the current working directory — no upward search is
    performed.

    Parameters
    ----------
    config_path : str | Path | None, optional
        Explicit path to the config file. Defaults to ``./config.yaml``.

    Returns
    -------
    DictConfig
        The parsed configuration.

    Raises
    ------
    FileNotFoundError
        If the configuration file does not exist at the given path.
    """
    path = Path(config_path) if config_path is not None else Path("config.yaml")
    if not path.is_file():
        raise FileNotFoundError(
            f"Configuration file not found: {path}. Pass it explicitly "
            "with --config-path or run from the project root."
        )
    return OmegaConf.load(path)
