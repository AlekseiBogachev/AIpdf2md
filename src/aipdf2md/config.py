"""Configuration and environment loading for the AIpdf2md agent."""

from pathlib import Path

from dotenv import load_dotenv
from omegaconf import DictConfig, OmegaConf


def _find_upwards(filename: str) -> Path:
    """Search for a file from the cwd upwards, then from this module upwards.

    Parameters
    ----------
    filename : str
        Name of the file to look for (e.g. ``"config.yaml"``).

    Returns
    -------
    Path
        The located file path.

    Raises
    ------
    FileNotFoundError
        If the file is not found in any candidate directory.
    """
    starts = [Path.cwd(), Path(__file__).resolve().parent]
    for start in starts:
        for directory in (start, *start.parents):
            candidate = directory / filename
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(
        f"Could not locate {filename!r} from the cwd or the package directory."
    )


def load_env(env_path: str | Path | None = None) -> Path:
    """Load environment variables from a .env file, overriding existing ones.

    Parameters
    ----------
    env_path : str | Path | None, optional
        Explicit path to the .env file. When omitted, the file is searched
        from the current working directory upwards.

    Returns
    -------
    Path
        The path of the loaded .env file.
    """
    path = Path(env_path) if env_path is not None else _find_upwards(".env")
    load_dotenv(path, override=True)
    return path


def load_config(config_path: str | Path | None = None) -> DictConfig:
    """Load the YAML agent configuration.

    Parameters
    ----------
    config_path : str | Path | None, optional
        Explicit path to the config file. When omitted, ``config.yaml`` is
        searched from the current working directory upwards.

    Returns
    -------
    DictConfig
        The parsed configuration.
    """
    path = (
        Path(config_path)
        if config_path is not None
        else _find_upwards("config.yaml")
    )
    return OmegaConf.load(path)
