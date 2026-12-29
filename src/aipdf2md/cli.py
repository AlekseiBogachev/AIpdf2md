"""Command-line interface for AIpdf2md.

This module is intentionally thin: it only defines the CLI interface and
delegates all work to the stage pipelines
(:mod:`aipdf2md.pdf_parser.pipeline` and successors). Bare ``aipdf2md``
prints the help; every stage is an explicit subcommand.
"""

from pathlib import Path

import click

_CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


@click.group(context_settings=_CONTEXT_SETTINGS)
def cli() -> None:
    """Prepare tooling-catalog data: PDF -> Markdown -> JSON."""


@cli.command(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--input-file",
    "-i",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Single PDF file to convert. Omit to batch-convert every PDF in "
    "the configured pdf_parser.input_dir.",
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
    "<pdf_parser.output_dir>/<name>/ (one directory per catalog).",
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
def convert(
    input_file: Path | None,
    output_file: Path | None,
    start: int | None,
    end: int | None,
    split_pages: bool,
    config_path: Path | None,
    resume: bool,
) -> None:
    """Convert PDF documents into Markdown files."""
    from aipdf2md.pdf_parser.pipeline import run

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


@cli.command(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--catalog",
    "catalog",
    default=None,
    help="Restrict the run to one catalog name (the Markdown directory "
    "name). Default: every catalog under pdf_parser.output_dir (repair) "
    "or json_extractor.input_dir (cards/extract/validate).",
)
@click.option(
    "--detect-only",
    is_flag=True,
    default=False,
    help="Stop after detection: no LLM/VLM calls, nothing is "
    "overwritten. Automatic detection lists candidates in the report "
    "and log; a manual --pages list reports only their count.",
)
@click.option(
    "--pages",
    "pages",
    default=None,
    help="Comma-separated page numbers to repair manually (requires "
    "--catalog; skips detection and the confirm step).",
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
def repair(
    catalog: str | None,
    detect_only: bool,
    pages: str | None,
    config_path: Path | None,
    resume: bool,
) -> None:
    """Detect and repair pages whose tables broke during conversion."""
    from aipdf2md.pdf_parser.repair import run

    if pages is not None and catalog is None:
        raise click.UsageError("--pages requires --catalog.")
    page_list = None
    if pages is not None:
        try:
            page_list = [int(part) for part in pages.split(",")]
        except ValueError as exc:
            raise click.UsageError(
                "--pages must be comma-separated integers."
            ) from exc
    try:
        report = run(
            catalog=catalog,
            detect_only=detect_only,
            pages=page_list,
            config_path=config_path,
            resume=resume,
        )
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(report)


@cli.command(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--catalog",
    "catalog",
    default=None,
    help="Restrict the run to one catalog name (the Markdown directory "
    "name). Default: every catalog under pdf_parser.output_dir (repair) "
    "or json_extractor.input_dir (cards/extract/validate).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Rebuild cards that already exist.",
)
@click.option(
    "--config-path",
    "-c",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to config.yaml. Defaults to ./config.yaml.",
)
def cards(catalog: str | None, force: bool, config_path: Path | None) -> None:
    """Build catalog cards (manufacturer, series map, units legend)."""
    from aipdf2md.json_extractor.cards import run

    try:
        report = run(catalog=catalog, force=force, config_path=config_path)
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(report)


@cli.command(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--catalog",
    "catalog",
    default=None,
    help="Restrict the run to one catalog name (the Markdown directory "
    "name). Default: every catalog under pdf_parser.output_dir (repair) "
    "or json_extractor.input_dir (cards/extract/validate).",
)
@click.option(
    "--config-path",
    "-c",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to config.yaml. Defaults to ./config.yaml.",
)
def validate(catalog: str | None, config_path: Path | None) -> None:
    """Validate the extraction JSONL (schema, duplicates, coverage)."""
    from aipdf2md.json_extractor.validate import run

    try:
        report, ok = run(catalog=catalog, config_path=config_path)
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(report)
    if not ok:
        raise SystemExit(1)


@cli.command(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--catalog",
    "catalog",
    default=None,
    help="Restrict the run to one catalog name (the Markdown directory "
    "name). Default: every catalog under pdf_parser.output_dir (repair) "
    "or json_extractor.input_dir (cards/extract/validate).",
)
@click.option(
    "--limit",
    "limit",
    type=click.IntRange(min=1),
    default=None,
    help="Process at most this many table-bearing pages per catalog "
    "during normal extraction (pilot runs; ignored with --retry-failed).",
)
@click.option(
    "--retry-failed",
    is_flag=True,
    default=False,
    help="Reprocess only the pages listed in the catalogs' failures files.",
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
def extract(
    catalog: str | None,
    limit: int | None,
    retry_failed: bool,
    config_path: Path | None,
    resume: bool,
) -> None:
    """Extract tooling records from the converted catalogs into JSONL."""
    from aipdf2md.json_extractor.pipeline import run

    try:
        report = run(
            catalog=catalog,
            limit=limit,
            retry_failed=retry_failed,
            config_path=config_path,
            resume=resume,
        )
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(report)
