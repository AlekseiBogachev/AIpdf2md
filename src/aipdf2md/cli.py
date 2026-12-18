"""Command-line interface for AIpdf2md.

This module is intentionally thin: it only defines the CLI interface and
delegates all work to :mod:`aipdf2md.pipeline`.
"""

from pathlib import Path

import click


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--input-file",
    "-i",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Single PDF file to convert. Omit to batch-convert every PDF in "
    "the configured paths.raw_dir.",
)
@click.option(
    "--output-file",
    "-o",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Output Markdown path (pages directory with --split-pages). "
    "Required when --input-file is given.",
)
@click.option(
    "--start",
    "-s",
    type=click.IntRange(min=1),
    default=None,
    help="1-based first page to convert (only with --input-file).",
)
@click.option(
    "--end",
    "-e",
    type=click.IntRange(min=1),
    default=None,
    help="1-based last page to convert (only with --input-file).",
)
@click.option(
    "--split-pages",
    is_flag=True,
    default=False,
    help="Write each converted page to its own Markdown file instead of "
    "one combined file. With --input-file, --output-file names the pages "
    "directory; in batch mode pages go to "
    "<paths.processed_dir>/<name>_pages/.",
)
@click.option(
    "--config-path",
    "-c",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to config.yaml. Defaults to ./config.yaml.",
)
@click.option(
    "--resume",
    is_flag=True,
    default=False,
    help="Resume the run from its last checkpoint (same command line).",
)
def cli(
    input_file: Path | None,
    output_file: Path | None,
    start: int | None,
    end: int | None,
    split_pages: bool,
    config_path: Path | None,
    resume: bool,
) -> None:
    """Convert PDF documents into Markdown files."""
    from aipdf2md.pipeline import run

    if input_file is None:
        ignored = [
            name
            for name, value in (("-o", output_file), ("-s", start), ("-e", end))
            if value is not None
        ]
        if ignored:
            click.echo(
                "Warning: without --input-file these options are ignored: "
                + ", ".join(ignored)
            )
    elif output_file is None:
        raise click.UsageError("--output-file is required with --input-file.")

    try:
        report = run(
            input_file=input_file,
            output_file=output_file if input_file is not None else None,
            start=start if input_file is not None else None,
            end=end if input_file is not None else None,
            config_path=config_path,
            resume=resume,
            split_pages=split_pages,
        )
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(report)
