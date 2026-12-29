"""Pydantic schemas of the JSON extraction stage.

``CatalogCard`` is the per-catalog context built by ``aipdf2md cards``
and consumed by the extraction pipeline. ``TableExtraction`` is the
structured LLM response for one table (chunk). ``ToolRecord`` is one
extracted tooling position — one line of the output JSONL.
"""

from typing import Literal

from pydantic import BaseModel, Field


class SeriesEntry(BaseModel):
    """What the catalog states about one marketing series/group."""

    designation: str | None = Field(
        default=None,
        description="Short series description as printed (verbatim).",
    )
    tool_type: str | None = Field(
        default=None, description="Tool type of the series."
    )
    operation: str | None = Field(
        default=None, description="Operation the series performs."
    )
    standard: str | None = Field(
        default=None, description="Standards (DIN/ISO/GOST/…), verbatim."
    )
    tool_material: str | None = Field(
        default=None, description="Tool material / grade / coating."
    )
    pages: str | None = Field(
        default=None,
        description="Page range listing the series' products, as printed.",
    )


class CatalogCard(BaseModel):
    """Structured facts about one catalog (the "catalog card")."""

    catalog: str = Field(description="Catalog id (Markdown directory name).")
    manufacturer: str | None = Field(
        default=None,
        description="Tool manufacturer brand (e.g. GESAC, TACTIC), "
        "not the distributor.",
    )
    year: str | None = Field(
        default=None, description="Catalog edition year(s), verbatim."
    )
    domain: str | None = Field(
        default=None,
        description="The catalog's tooling domain, one concise phrase.",
    )
    series_map: dict[str, SeriesEntry] = Field(
        default_factory=dict,
        description="Marketing series/group code -> series facts.",
    )
    units_glossary: dict[str, str] = Field(
        default_factory=dict,
        description="Parameter abbreviation -> meaning/units, from the "
        "catalog's legend/nomenclature sections.",
    )
    material_groups: str | None = Field(
        default=None,
        description="Workpiece-material group conventions (P/M/N/… "
        "with hardness ranges), one concise string.",
    )
    notes: str | None = Field(
        default=None,
        description="Peculiarities worth knowing when reading the "
        "catalog's tables.",
    )
    source_pages: list[int] = Field(
        default_factory=list,
        description="Page numbers the card was built from.",
    )


class ExtractedParameter(BaseModel):
    """One parameter of an extracted item, value as printed."""

    name: str = Field(description="Parameter name as printed.")
    raw: str = Field(description="Cell text, verbatim (never normalized).")
    unit: str | None = Field(
        default=None,
        description="Unit from the column/row header, or null.",
    )


class ExtractedItem(BaseModel):
    """One entity row (or column, for transposed tables)."""

    article: str = Field(
        description="Order code verbatim; for cutting-conditions rows "
        "without a code — the row key (size or material label)."
    )
    parameters: list[ExtractedParameter] = Field(
        default_factory=list,
        description="Every other column (or row, when transposed).",
    )


class TableExtraction(BaseModel):
    """Structured LLM response for one table (chunk) of a page."""

    table_kind: Literal[
        "product",
        "spare_parts",
        "cutting_conditions",
        "material_groups",
        "toc",
        "other",
    ] = Field(description="Semantic kind of the table.")
    series: str | None = Field(
        default=None,
        description="Marketing series/group code (from the page "
        "headings or the catalog card), or null.",
    )
    tool_type: str | None = Field(default=None, description="Tool type.")
    operation: str | None = Field(
        default=None, description="Operation the tool performs."
    )
    designation: str | None = Field(
        default=None, description="Human-readable product designation."
    )
    standard: str | None = Field(
        default=None, description="Standards (DIN/ISO/GOST/…), verbatim."
    )
    tool_material: str | None = Field(
        default=None, description="Tool material / grade / coating."
    )
    workpiece_materials: list[str] | None = Field(
        default=None,
        description="Workpiece material groups stated for the table.",
    )
    compatible_tools: list[str] | None = Field(
        default=None,
        description="Compatible/companion tooling (e.g. inserts for a "
        "holder), codes or short descriptors as printed.",
    )
    cutting_conditions: str | None = Field(
        default=None,
        description="Cutting conditions stated next to the product, free text.",
    )
    material_groups: list[str] | None = Field(
        default=None,
        description="For material_groups tables: the stated group "
        "labels (e.g. P1-P2, M1-M3).",
    )
    items: list[ExtractedItem] = Field(
        default_factory=list,
        description="Extracted positions; empty for toc/material_groups/"
        "other tables.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Extraction problems worth recording.",
    )


class Parameter(BaseModel):
    """One typed parameter of a record."""

    name: str = Field(description="Parameter name as printed.")
    value: float | int | str | list[float | int] = Field(
        description="Typed value: number, [lo, hi] range, or string."
    )
    unit: str | None = Field(
        default=None, description="Unit (None when undetermined)."
    )
    raw: str = Field(description="Cell text, verbatim.")


class ToolRecord(BaseModel):
    """One extracted tooling position — one output JSONL line."""

    id: str = Field(
        description="Deterministic id: sha1(catalog|page|table_index|"
        "row_index|article)[:16]."
    )
    article: str = Field(
        description="Order code, or another unique identifier from the "
        "context (e.g. the row key of a cutting-conditions row)."
    )
    catalog: str = Field(description="Catalog id (Markdown directory name).")
    page: int = Field(description="1-based catalog page number.")
    source_page_file: str = Field(description="Page file name.")
    table_index: int = Field(
        description="0-based ordinal of the source table on the page."
    )
    manufacturer: str = Field(description="Tool manufacturer brand.")
    record_kind: Literal["tool", "spare_part", "cutting_conditions"]
    tool_type: str | None = None
    operation: str | None = None
    series: str | None = None
    designation: str | None = None
    standard: str | None = None
    tool_material: str | None = None
    workpiece_materials: list[str] | None = None
    parameters: list[Parameter] = Field(default_factory=list)
    compatible_tools: list[str] | None = None
    cutting_conditions: str | None = None
    filled_from_card: list[str] | None = Field(
        default=None,
        description="Field names backfilled from the catalog card "
        "(null when everything came from the page).",
    )
    warnings: list[str] = Field(default_factory=list)
