"""Command-line interface for AIpdf2md.

This module is intentionally thin: it only defines the CLI interface and
delegates all work to :mod:`aipdf2md.agent`.
"""

from pathlib import Path

import click


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument(
    "pdf_path",
    type=click.Path(exists=False, path_type=Path),
)
@click.option(
    "--start",
    "-s",
    type=click.IntRange(min=1),
    default=None,
    help="1-based first page to convert. Defaults to the first page.",
)
@click.option(
    "--end",
    "-e",
    type=click.IntRange(min=1),
    default=None,
    help="1-based last page to convert. Defaults to the last page.",
)
def cli(pdf_path: Path, start: int | None, end: int | None) -> None:
    """Convert PDF_PATH (or a page range of it) into Markdown."""
    from aipdf2md.agent import run

    report = run(pdf_path, start, end)
    click.echo(report)
