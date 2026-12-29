"""Validation of the extraction JSONL output (``aipdf2md validate``).

The checks cover:

- per-line validation: every line of
  ``<json_extractor.output_dir>/<catalog>/records.jsonl`` parses and
  validates against :class:`~aipdf2md.json_extractor.schema.ToolRecord`,
  including the parameter value domain (a list must be a numeric
  ``[min, max]`` pair);
- per-record semantic checks: empty articles and ``tool`` records with
  null ``tool_type``/``operation``;
- cross-record checks: duplicate ids;
- coverage cross-check: the catalog is re-scanned with ``mdtables`` and
  compared against the records, the failures file and the per-page
  audit — table-bearing pages with zero records and no legitimate
  explanation are listed. Header-only tables carry the explained kind
  ``empty``; legacy empty audit lists remain accepted for compatibility.

Hard failures (unparseable line, schema/domain violation, duplicate
id) produce a non-zero exit code, so the command gates DB loads; soft
findings are report-only.
"""

import json
import logging
from pathlib import Path

from pydantic import ValidationError

from aipdf2md.config import load_config, load_env
from aipdf2md.json_extractor.pipeline import (
    failure_pages,
    find_table_pages,
    list_catalogs,
    read_jsonl,
)
from aipdf2md.json_extractor.schema import ToolRecord
from aipdf2md.log import setup_logging

logger = logging.getLogger(__name__)

#: Audit table kinds that legitimately produce no records.
_EXPLAINED_KINDS = {"toc", "material_groups", "other", "empty"}

#: Cap on individually listed findings per family per catalog.
_LIST_CAP = 50


def validate_jsonl(path: str | Path) -> dict:
    """Validate one records JSONL file.

    Parameters
    ----------
    path : str | Path
        The catalog's ``records.jsonl`` file.

    Returns
    -------
    dict
        ``total`` lines, ``kinds`` counts, ``hard`` and ``soft``
        finding lists.
    """
    hard: list[str] = []
    soft: list[str] = []
    kinds: dict[str, int] = {}
    seen_ids: set[str] = set()
    total = 0
    for lineno, line in enumerate(
        Path(path).read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        total += 1
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            hard.append(f"line {lineno}: unparseable JSON ({exc})")
            continue
        try:
            record = ToolRecord.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0]
            hard.append(
                f"line {lineno}: schema violation at "
                f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}"
            )
            continue
        if record.id in seen_ids:
            hard.append(f"line {lineno}: duplicate id {record.id}")
        seen_ids.add(record.id)
        if not record.article:
            soft.append(f"line {lineno}: empty article (page {record.page})")
        if record.record_kind == "tool" and (
            record.tool_type is None or record.operation is None
        ):
            soft.append(
                f"line {lineno}: tool record {record.article or '?'} "
                "with null tool_type/operation "
                f"(page {record.page})"
            )
        for param in record.parameters:
            if isinstance(param.value, list) and (
                len(param.value) != 2
                or not all(isinstance(v, int | float) for v in param.value)
            ):
                hard.append(
                    f"line {lineno}: parameter {param.name!r} of "
                    f"{record.article or '?'} is not a [min, max] pair"
                )
        kinds[record.record_kind] = kinds.get(record.record_kind, 0) + 1
    return {"total": total, "kinds": kinds, "hard": hard, "soft": soft}


def check_coverage(catalog: dict) -> list[str]:
    """Cross-check one catalog's extraction coverage (soft findings).

    Parameters
    ----------
    catalog : dict
        The catalog entry built by
        :func:`~aipdf2md.json_extractor.pipeline.list_catalogs`.

    Returns
    -------
    list[str]
        Findings: table-bearing pages with zero records, no failure
        entry and no legitimate explanation.
    """
    findings = []
    audit = {
        entry["page"]: entry for entry in read_jsonl(catalog["audit_path"])
    }
    record_pages = {
        record["page"] for record in read_jsonl(catalog["jsonl_path"])
    }
    failed = set(failure_pages(catalog["failures_path"]))
    for page in find_table_pages(catalog["pages_dir"]):
        if page in record_pages or page in failed:
            continue
        entry = audit.get(page)
        if entry is None:
            findings.append(
                f"page {page}: table-bearing page not processed yet"
            )
            continue
        kinds = {table["kind"] for table in entry["tables"]}
        # An empty set also accepts legacy audits written before
        # header-only tables received an explicit ``empty`` entry.
        if entry["records"] == 0 and not kinds <= _EXPLAINED_KINDS:
            findings.append(
                f"page {page}: zero records but table kinds are {sorted(kinds)}"
            )
    return findings


def _format_findings(lines: list[str], label: str, findings: list[str]) -> None:
    """Append a capped finding list to the report lines.

    Parameters
    ----------
    lines : list[str]
        The report lines to extend.
    label : str
        The finding family label.
    findings : list[str]
        The findings (capped at ``_LIST_CAP`` in the report).
    """
    for finding in findings[:_LIST_CAP]:
        lines.append(f"    {label}: {finding}")
    if len(findings) > _LIST_CAP:
        lines.append(f"    {label}: … and {len(findings) - _LIST_CAP} more")


def run(
    catalog: str | None = None,
    config_path: str | Path | None = None,
) -> tuple[str, bool]:
    """Validate the extraction output of the converted catalogs.

    Parameters
    ----------
    catalog : str | None, optional
        Restrict the run to one catalog name.
    config_path : str | Path | None, optional
        Explicit path to ``config.yaml``.

    Returns
    -------
    tuple[str, bool]
        The validation report and True when no hard failures were
        found (the intended exit-code signal).
    """
    load_env()
    cfg = load_config(config_path)
    setup_logging(
        cfg.logging.level,
        cfg.logging.dir,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
    )
    catalogs = list_catalogs(
        cfg.json_extractor.input_dir, cfg.json_extractor.output_dir, catalog
    )
    lines: list[str] = []
    hard_total = 0
    for entry in catalogs:
        name = entry["name"]
        jsonl = Path(entry["jsonl_path"])
        if not jsonl.is_file():
            lines.append(f"- `{name}` — no JSONL output, skipped")
            continue
        result = validate_jsonl(jsonl)
        coverage = check_coverage(entry)
        hard_total += len(result["hard"])
        kinds = ", ".join(
            f"{kind}={count}" for kind, count in sorted(result["kinds"].items())
        )
        lines.append(
            f"- `{name}` — {result['total']} record(s) ({kinds or 'none'}), "
            f"{len(result['hard'])} hard, {len(result['soft'])} soft, "
            f"{len(coverage)} coverage"
        )
        _format_findings(lines, "HARD", result["hard"])
        _format_findings(lines, "soft", result["soft"])
        _format_findings(lines, "coverage", coverage)
    verdict = "OK" if hard_total == 0 else f"{hard_total} HARD failure(s)"
    report = "\n".join([f"Validation finished: {verdict}", *lines])
    logger.info("validate run finished:\n%s", report)
    return report, hard_total == 0
