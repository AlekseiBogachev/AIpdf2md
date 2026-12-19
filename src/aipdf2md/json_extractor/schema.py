"""Pydantic schemas of the JSON extraction stage.

``CatalogCard`` is the per-catalog context built by ``aipdf2md cards``
and consumed by the extraction pipeline; ``ToolRecord`` (added with the
pipeline) is one extracted tooling position — one JSONL line.
"""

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

    catalog: str = Field(description="Catalog id (pages directory name).")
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
