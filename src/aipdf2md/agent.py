"""Agent implementation and deterministic orchestration for AIpdf2md.

Whole-document conversion is orchestrated deterministically: a Python loop
walks the pages, an LLM judge assesses conversion quality, and the triage
chain (docling -> docling+OCR -> VLM) runs in code. Single-page conversion
is handled by an autonomous LangChain agent.
"""

import json
from pathlib import Path

from langchain.agents import create_agent
from langchain_openrouter import ChatOpenRouter
from langgraph.errors import GraphRecursionError
from omegaconf import DictConfig
from pydantic import BaseModel, Field

from aipdf2md.config import load_config, load_env
from aipdf2md.prompts import JUDGE_PROMPT, SYSTEM_PROMPT
from aipdf2md.tools import (
    ALL_TOOLS,
    inspect_pdf,
    make_output_path,
    parse_page_docling,
    save_markdown,
    vlm_transcribe_page,
)

_JUDGE_MAX_CHARS = 8000
_AGENT_RECURSION_LIMIT = 50


class QualityAssessment(BaseModel):
    """Quality assessment of a single-page conversion result."""

    acceptable: bool = Field(
        description="Whether the conversion result is acceptable."
    )
    reason: str = Field(description="Brief justification of the verdict.")


def build_agent(config: DictConfig | None = None):
    """Build the single-page PDF-to-Markdown conversion agent.

    Parameters
    ----------
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    langgraph.graph.state.CompiledStateGraph
        The compiled agent graph.
    """
    cfg = config if config is not None else load_config()
    model = ChatOpenRouter(
        model=cfg.agent.model,
        temperature=cfg.agent.temperature,
        base_url=cfg.base_url,
    )
    return create_agent(
        model=model,
        tools=ALL_TOOLS,
        system_prompt=SYSTEM_PROMPT,
    )


def judge_quality(
    text: str,
    page: int,
    config: DictConfig | None = None,
) -> QualityAssessment:
    """Assess the quality of a converted page with an LLM judge.

    The judge is a single structured-output call: it receives (a possibly
    truncated) page text and returns an accept/reject verdict. Judge
    failures are treated as "unacceptable" so the triage chain escalates.

    Parameters
    ----------
    text : str
        The conversion result to assess.
    page : int
        1-based page number the text belongs to.
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    QualityAssessment
        The verdict with a brief justification.
    """
    cfg = config if config is not None else load_config()
    excerpt = text
    if len(excerpt) > _JUDGE_MAX_CHARS:
        half = _JUDGE_MAX_CHARS // 2
        excerpt = excerpt[:half] + "\n...\n" + excerpt[-half:]
    prompt = f"{JUDGE_PROMPT}\n\nPage number: {page}\n---\n{excerpt}\n---"
    judge = ChatOpenRouter(
        model=cfg.agent.model,
        temperature=cfg.agent.temperature,
        base_url=cfg.base_url,
    ).with_structured_output(QualityAssessment)
    try:
        return judge.invoke(prompt)
    except Exception as exc:  # noqa: BLE001 - escalate on any judge failure
        return QualityAssessment(
            acceptable=False, reason=f"judge call failed: {exc}"
        )


def convert_page(
    pdf_path: str | Path,
    page: int,
    config: DictConfig | None = None,
) -> tuple[str, str]:
    """Convert one PDF page to Markdown via the deterministic triage chain.

    Tries docling, then docling with OCR, then the VLM, keeping the first
    result the LLM judge accepts.

    Parameters
    ----------
    pdf_path : str | Path
        Path to the PDF file.
    page : int
        1-based page number.
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    tuple[str, str]
        The Markdown text and the conversion method used
        (``"docling"``, ``"docling+OCR"`` or ``"VLM"``).
    """
    cfg = config if config is not None else load_config()
    path = str(pdf_path)

    text = parse_page_docling.invoke(
        {"pdf_path": path, "page": page, "use_ocr": False}
    )
    if judge_quality(text, page, cfg).acceptable:
        return text, "docling"

    text = parse_page_docling.invoke(
        {"pdf_path": path, "page": page, "use_ocr": True}
    )
    if judge_quality(text, page, cfg).acceptable:
        return text, "docling+OCR"

    text = vlm_transcribe_page.invoke({"pdf_path": path, "page": page})
    return text, "VLM"


def convert_document(
    pdf_path: str | Path,
    config: DictConfig | None = None,
) -> str:
    """Convert a whole PDF document to Markdown, page by page.

    The page loop, result assembly and saving are deterministic; the LLM
    is used only to judge conversion quality and (as a fallback) to
    transcribe pages with the VLM.

    Parameters
    ----------
    pdf_path : str | Path
        Path to the PDF file.
    config : DictConfig | None, optional
        Agent configuration. When omitted, it is loaded from
        ``config.yaml``.

    Returns
    -------
    str
        A report with the output path and the method used per page.
    """
    cfg = config if config is not None else load_config()
    info = json.loads(inspect_pdf.invoke({"pdf_path": str(pdf_path)}))
    if not info["exists"]:
        return f"Error: file not found: {pdf_path}"
    if info.get("error"):
        return f"Error: cannot read {pdf_path}: {info['error']}"
    page_count = info["page_count"]
    if page_count == 0:
        return f"Error: the PDF file contains 0 pages: {pdf_path}"

    methods: dict[int, str] = {}
    parts: list[str] = []
    for page in range(1, page_count + 1):
        text, method = convert_page(pdf_path, page, cfg)
        if text.startswith("ERROR:"):
            method = f"{method} (failed)"
            text = f"*{text}*"
        methods[page] = method
        parts.append(f"## Page {page}\n\n{text}")

    out_path = make_output_path.invoke({"pdf_path": str(pdf_path)})
    save_markdown.invoke(
        {
            "text": "\n\n".join(parts),
            "output_path": out_path,
            "append": False,
        }
    )

    lines = [
        f"The PDF file `{pdf_path}` ({page_count} pages) has been "
        "converted to Markdown.",
        "",
        f"**Output path:** `{out_path}`",
        "",
        "**Conversion method per page:**",
    ]
    lines += [f"- Page {page}: {method}" for page, method in methods.items()]
    failed = [p for p, m in methods.items() if m.endswith("(failed)")]
    if failed:
        pages = ", ".join(str(p) for p in failed)
        lines += ["", f"**Failed pages:** {pages}"]
    return "\n".join(lines)


def run(pdf_path: str | Path, page: int | None = None) -> str:
    """Convert a PDF file (or one page of it) into Markdown.

    Loads environment variables from ``.env`` (overriding existing ones).
    Whole-document conversion runs the deterministic pipeline;
    single-page conversion runs the autonomous agent.

    Parameters
    ----------
    pdf_path : str | Path
        Path to the PDF file.
    page : int | None, optional
        1-based page number. When None, the whole document is converted.

    Returns
    -------
    str
        A report (whole document) or the agent's final message (one page).
    """
    load_env()
    cfg = load_config()
    if page is None:
        return convert_document(pdf_path, cfg)

    agent = build_agent(cfg)
    task = f"Convert page {page} of the PDF file into Markdown: {pdf_path}"
    try:
        result = agent.invoke(
            {"messages": [{"role": "user", "content": task}]},
            {"recursion_limit": _AGENT_RECURSION_LIMIT},
        )
    except GraphRecursionError:
        return (
            "Error: the agent exceeded its step limit while converting "
            f"page {page} of {pdf_path}."
        )
    return str(result["messages"][-1].content)
