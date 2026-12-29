"""Quality judge for PDF -> Markdown decisions (quality, confirm, accept).

Three verdict operations share one contract and dispatch on
``pdf_parser.judge.backend``:

- :func:`judge_quality` — is a converted page text acceptable (used by
  ``convert`` quality triage)?
- :func:`confirm_broken` — is a heuristically flagged page genuinely
  broken (used by ``repair`` before spending a VLM call)?
- :func:`judge_repair` — is the VLM re-transcription structurally strictly
  better than the original (used by ``repair`` before replacing a page)?

Two backends implement the contract:

- ``chat`` — an OpenAI-compatible chat model called with structured
  output (``ChatOpenAI.with_structured_output``); the verdict carries the
  model's free-text ``reason``.
- ``jev`` — the TypeSafe Jev decision model (a LangChain
  ``BaseDecisionModel`` via ``langchain-typesafe``). Each request asks a
  ``Noul`` verdict question and a diagnostic ``Choice`` question about
  the page text; the verdict is ``noul >= judge.jev.threshold`` and the
  reason is built deterministically from the probability, the choice
  confidence and the pinned model snapshot.

Any judge invocation or response-processing failure yields a negative
verdict (unacceptable / not broken / not better), so the calling stage
keeps its safe fallback behavior. Configuration loading happens before
this contract applies.
"""

import logging
import os

from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from langchain_typesafe import (
    Choice,
    ClassifierResponse,
    Noul,
    NoulCriteria,
    TypeSafeClassifier,
)
from omegaconf import DictConfig
from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

from aipdf2md.config import load_config
from aipdf2md.pdf_parser.prompts import (
    CONFIRM_PROMPT,
    JEV_ACCEPT_CRITERIA_FALSE,
    JEV_ACCEPT_CRITERIA_TRUE,
    JEV_ACCEPT_IMPROVEMENT_CRITERIA,
    JEV_ACCEPT_IMPROVEMENT_QUESTION,
    JEV_ACCEPT_QUESTION,
    JEV_CONFIRM_CRITERIA_FALSE,
    JEV_CONFIRM_CRITERIA_TRUE,
    JEV_CONFIRM_QUESTION,
    JEV_CONFIRM_REASON_CRITERIA,
    JEV_CONFIRM_REASON_QUESTION,
    JEV_QUALITY_CRITERIA_FALSE,
    JEV_QUALITY_CRITERIA_TRUE,
    JEV_QUALITY_DEFECT_CRITERIA,
    JEV_QUALITY_DEFECT_QUESTION,
    JEV_QUALITY_QUESTION,
    JUDGE_PROMPT,
    REPAIR_JUDGE_PROMPT,
)
from aipdf2md.text import truncate_excerpt

logger = logging.getLogger(__name__)


class QualityAssessment(BaseModel):
    """Quality assessment of a single-page conversion result.

    ``probability``, ``threshold`` and ``model`` are Jev metadata: not
    part of the JSON schema sent to the chat model, and ``None`` for the
    chat backend.
    """

    acceptable: bool = Field(
        description="Whether the conversion result is acceptable."
    )
    reason: str = Field(description="Brief justification of the verdict.")
    probability: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Jev noul probability of the positive verdict.",
    )
    threshold: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Threshold the probability was compared against.",
    )
    model: SkipJsonSchema[str | None] = Field(
        default=None,
        description="Model snapshot that answered the request.",
    )


class BrokenVerdict(BaseModel):
    """Confirm verdict for a heuristically flagged page.

    ``probability``, ``threshold`` and ``model`` are Jev metadata: not
    part of the JSON schema sent to the chat model, and ``None`` for the
    chat backend.
    """

    broken: bool = Field(
        description="Whether the page's table content is genuinely broken."
    )
    reason: str = Field(description="Brief justification of the verdict.")
    probability: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Jev noul probability of the positive verdict.",
    )
    threshold: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Threshold the probability was compared against.",
    )
    model: SkipJsonSchema[str | None] = Field(
        default=None,
        description="Model snapshot that answered the request.",
    )


class AcceptVerdict(BaseModel):
    """Old-vs-new structural comparison verdict.

    ``probability``, ``threshold`` and ``model`` are Jev metadata: not
    part of the JSON schema sent to the chat model, and ``None`` for the
    chat backend.
    """

    better: bool = Field(
        description="Whether NEW is structurally strictly better than OLD."
    )
    reason: str = Field(description="Brief justification of the verdict.")
    probability: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Jev noul probability of the positive verdict.",
    )
    threshold: SkipJsonSchema[float | None] = Field(
        default=None,
        description="Threshold the probability was compared against.",
    )
    model: SkipJsonSchema[str | None] = Field(
        default=None,
        description="Model snapshot that answered the request.",
    )


def judge_model_name(cfg: DictConfig) -> str:
    """Return the configured judge model name for statistics logging.

    Parameters
    ----------
    cfg : DictConfig
        The configuration (``pdf_parser.judge.*``).

    Returns
    -------
    str
        ``pdf_parser.judge.model`` for the ``chat`` backend, or the
        configured Jev model alias for the ``jev`` backend. Callers
        prefer the response's pinned snapshot after a successful call.
    """
    judge_cfg = cfg.pdf_parser.judge
    if str(judge_cfg.backend) == "jev":
        return str(judge_cfg.jev.model)
    return str(judge_cfg.model)


def _make_structured_llm(cfg: DictConfig, schema: type[BaseModel]) -> Runnable:
    """Build a structured-output chat judge from the configuration.

    Parameters
    ----------
    cfg : DictConfig
        The configuration (``judge.*`` and ``provider.*`` sections).
    schema : type[BaseModel]
        The pydantic model of the verdict.

    Returns
    -------
    Runnable
        The structured-output runnable.
    """
    return ChatOpenAI(
        model=cfg.pdf_parser.judge.model,
        temperature=cfg.pdf_parser.judge.temperature,
        base_url=cfg.provider.base_url,
        max_tokens=cfg.pdf_parser.judge.max_tokens,
        timeout=cfg.pdf_parser.judge.timeout,
        max_retries=cfg.pdf_parser.judge.max_retries,
    ).with_structured_output(schema)


def _make_jev_classifier(cfg: DictConfig) -> Runnable:
    """Build the TypeSafe Jev classifier runnable from the configuration.

    Parameters
    ----------
    cfg : DictConfig
        The configuration (``judge.*``, ``judge.jev.*``).

    Returns
    -------
    Runnable
        The Jev classifier, wrapped with LangChain retries when
        ``judge.max_retries > 0``.
    """
    classifier = TypeSafeClassifier(
        model=str(cfg.pdf_parser.judge.jev.model),
        api_key=os.environ.get("OPENAI_API_KEY", ""),
        base_url=str(cfg.pdf_parser.judge.jev.base_url),
        timeout=float(cfg.pdf_parser.judge.timeout),
    )
    attempts = int(cfg.pdf_parser.judge.max_retries) + 1
    if attempts > 1:
        return classifier.with_retry(stop_after_attempt=attempts)
    return classifier


def _format_jev_reason(
    probability: float,
    threshold: float,
    passed: bool,
    label: str,
    choice: str,
    confidence: float,
    model: str,
) -> str:
    """Format a deterministic verdict reason for the Jev backend.

    Parameters
    ----------
    probability : float
        ``noul`` probability of the positive verdict.
    threshold : float
        Threshold the probability was compared against.
    passed : bool
        Whether ``probability >= threshold``.
    label : str
        Name of the diagnostic ``Choice`` question.
    choice : str
        Selected choice label.
    confidence : float
        Confidence of the selected choice.
    model : str
        Model snapshot reported by the response.

    Returns
    -------
    str
        A reason such as
        ``jev noul=0.04 (< 0.5); defect=missing_content (0.92);
        model=typesafe/jev-1.16``.
    """
    relation = ">=" if passed else "<"
    return (
        f"jev noul={probability:.2f} ({relation} {threshold:g}); "
        f"{label}={choice} ({confidence:.2f}); model={model}"
    )


def _read_jev_response(
    response: ClassifierResponse,
    verdict_id: str,
    choice_id: str,
    cfg: DictConfig,
) -> tuple[bool, str, float, float, str]:
    """Turn a Jev response into a verdict, reason and metadata.

    Parameters
    ----------
    response : ClassifierResponse
        The validated decision-model response.
    verdict_id : str
        Question id of the ``Noul`` verdict.
    choice_id : str
        Question id of the diagnostic ``Choice``.
    cfg : DictConfig
        The configuration (``judge.jev.threshold``).

    Returns
    -------
    tuple of (bool, str, float, float, str)
        Verdict, deterministic reason, ``noul`` probability, threshold,
        and the pinned model snapshot.
    """
    probability = float(response.nouls[verdict_id].noul)
    threshold = float(cfg.pdf_parser.judge.jev.threshold)
    passed = probability >= threshold
    answer = response.choices[choice_id]
    reason = _format_jev_reason(
        probability,
        threshold,
        passed,
        choice_id,
        answer.choice,
        float(answer.confidence),
        response.model,
    )
    return passed, reason, probability, threshold, response.model


def _jev_failure_metadata(cfg: DictConfig) -> dict:
    """Return Jev metadata fields to attach to a failed verdict.

    Parameters
    ----------
    cfg : DictConfig
        The configuration (``judge.jev.*``).

    Returns
    -------
    dict
        ``threshold`` and configured ``model`` alias; ``probability`` is
        left unknown.
    """
    return {
        "threshold": float(cfg.pdf_parser.judge.jev.threshold),
        "model": str(cfg.pdf_parser.judge.jev.model),
    }


def judge_quality(
    text: str,
    page: int,
    config: DictConfig | None = None,
) -> QualityAssessment:
    """Assess the quality of a converted page with the configured judge.

    With the ``chat`` backend the judge is a single structured-output
    call capped at ``judge.max_tokens`` and failing fast
    (``judge.timeout``, ``judge.max_retries``). With the ``jev`` backend
    the page text is sent as state to the TypeSafe Jev decision model,
    which answers a ``Noul`` acceptance question and a diagnostic
    ``Choice`` defect question in one request; the verdict is
    ``noul >= judge.jev.threshold``. Texts longer than
    ``judge.max_chars`` are truncated symmetrically (head + tail);
    ``max_chars: 0`` disables truncation. Judge invocation and
    response-processing failures are treated as "unacceptable" so the
    triage chain escalates.

    Parameters
    ----------
    text : str
        The conversion result to assess.
    page : int
        1-based page number the text belongs to.
    config : DictConfig | None, optional
        The configuration. When omitted, ``config.yaml`` is loaded.

    Returns
    -------
    QualityAssessment
        The verdict with a brief justification (and Jev metadata for the
        ``jev`` backend).
    """
    cfg = config if config is not None else load_config()
    excerpt = truncate_excerpt(text, int(cfg.pdf_parser.judge.max_chars))
    if str(cfg.pdf_parser.judge.backend) == "jev":
        state = {"page": page, "markdown": excerpt}
        questions = {
            "acceptable": Noul(
                instructions=JEV_QUALITY_QUESTION,
                criteria=NoulCriteria(
                    true=JEV_QUALITY_CRITERIA_TRUE,
                    false=JEV_QUALITY_CRITERIA_FALSE,
                ),
            ),
            "defect": Choice(
                instructions=JEV_QUALITY_DEFECT_QUESTION,
                criteria=JEV_QUALITY_DEFECT_CRITERIA,
            ),
        }
        logger.debug(
            "jev judge request for page %d:\nstate=%s\nquestions=%s",
            page,
            state,
            questions,
        )
        try:
            response = _make_jev_classifier(cfg).invoke(
                {"state": state, "questions": questions}
            )
            acceptable, reason, probability, threshold, model = (
                _read_jev_response(response, "acceptable", "defect", cfg)
            )
        except Exception as exc:  # noqa: BLE001 - escalate on any failure
            logger.exception("judge call failed for page %d", page)
            return QualityAssessment(
                acceptable=False,
                reason=f"judge call failed: {exc}",
                **_jev_failure_metadata(cfg),
            )
        verdict = QualityAssessment(
            acceptable=acceptable,
            reason=reason,
            probability=probability,
            threshold=threshold,
            model=model,
        )
    else:
        prompt = f"{JUDGE_PROMPT}\n\nPage number: {page}\n---\n{excerpt}\n---"
        logger.debug("judge prompt for page %d:\n%s", page, prompt)
        try:
            verdict = _make_structured_llm(cfg, QualityAssessment).invoke(
                prompt
            )
        except Exception as exc:  # noqa: BLE001 - escalate on any failure
            logger.exception("judge call failed for page %d", page)
            return QualityAssessment(
                acceptable=False,
                reason=f"judge call failed: {exc}",
            )
    logger.info(
        "judge verdict for page %d: acceptable=%s (%s)",
        page,
        verdict.acceptable,
        verdict.reason,
    )
    return verdict


def confirm_broken(
    page_text: str,
    triggers: list[str],
    cfg: DictConfig,
) -> BrokenVerdict:
    """Confirm a flagged page as genuinely broken with the configured judge.

    With the ``chat`` backend the page text and heuristic signals are
    sent in one structured-output prompt; with the ``jev`` backend the
    text and signals form the state of a Jev request asking whether the
    table content is genuinely broken and why.

    Parameters
    ----------
    page_text : str
        The current page content.
    triggers : list[str]
        The heuristic signals that flagged the page.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    BrokenVerdict
        The verdict; on any invocation or response-processing failure
        the page counts as unconfirmed (left for a future run).
    """
    excerpt = truncate_excerpt(page_text, int(cfg.pdf_parser.judge.max_chars))
    if str(cfg.pdf_parser.judge.backend) == "jev":
        state = {"heuristics": list(triggers), "markdown": excerpt}
        questions = {
            "broken": Noul(
                instructions=JEV_CONFIRM_QUESTION,
                criteria=NoulCriteria(
                    true=JEV_CONFIRM_CRITERIA_TRUE,
                    false=JEV_CONFIRM_CRITERIA_FALSE,
                ),
            ),
            "reason": Choice(
                instructions=JEV_CONFIRM_REASON_QUESTION,
                criteria=JEV_CONFIRM_REASON_CRITERIA,
            ),
        }
        logger.debug(
            "jev confirm request:\nstate=%s\nquestions=%s", state, questions
        )
        try:
            response = _make_jev_classifier(cfg).invoke(
                {"state": state, "questions": questions}
            )
            broken, reason, probability, threshold, model = _read_jev_response(
                response, "broken", "reason", cfg
            )
        except Exception as exc:  # noqa: BLE001 - skip page on any failure
            logger.exception("confirm call failed")
            return BrokenVerdict(
                broken=False,
                reason=f"confirm failed: {exc}",
                **_jev_failure_metadata(cfg),
            )
        verdict = BrokenVerdict(
            broken=broken,
            reason=reason,
            probability=probability,
            threshold=threshold,
            model=model,
        )
    else:
        prompt = (
            f"{CONFIRM_PROMPT}\n\nHeuristic signals: {', '.join(triggers)}\n"
            f"---\n{excerpt}\n---"
        )
        logger.debug("confirm prompt:\n%s", prompt)
        try:
            verdict = _make_structured_llm(cfg, BrokenVerdict).invoke(prompt)
        except Exception as exc:  # noqa: BLE001 - skip page on any failure
            logger.exception("confirm call failed")
            return BrokenVerdict(broken=False, reason=f"confirm failed: {exc}")
    logger.info(
        "confirm verdict: broken=%s (%s)", verdict.broken, verdict.reason
    )
    return verdict


def judge_repair(
    old_text: str,
    new_text: str,
    cfg: DictConfig,
) -> AcceptVerdict:
    """Compare the old and new page versions with the configured judge.

    With the ``chat`` backend both texts are sent in one structured-output
    prompt; with the ``jev`` backend they form the state of a Jev request
    asking whether the new version is structurally strictly better.

    Parameters
    ----------
    old_text, new_text : str
        The current page content and its VLM re-transcription.
    cfg : DictConfig
        The configuration.

    Returns
    -------
    AcceptVerdict
        The verdict; on any invocation or response-processing failure
        the old version is kept.
    """
    max_chars = int(cfg.pdf_parser.judge.max_chars)
    old_excerpt = truncate_excerpt(old_text, max_chars)
    new_excerpt = truncate_excerpt(new_text, max_chars)
    if str(cfg.pdf_parser.judge.backend) == "jev":
        state = {"old": old_excerpt, "new": new_excerpt}
        questions = {
            "better": Noul(
                instructions=JEV_ACCEPT_QUESTION,
                criteria=NoulCriteria(
                    true=JEV_ACCEPT_CRITERIA_TRUE,
                    false=JEV_ACCEPT_CRITERIA_FALSE,
                ),
            ),
            "improvement": Choice(
                instructions=JEV_ACCEPT_IMPROVEMENT_QUESTION,
                criteria=JEV_ACCEPT_IMPROVEMENT_CRITERIA,
            ),
        }
        logger.debug(
            "jev repair judge request:\nstate=%s\nquestions=%s",
            state,
            questions,
        )
        try:
            response = _make_jev_classifier(cfg).invoke(
                {"state": state, "questions": questions}
            )
            better, reason, probability, threshold, model = _read_jev_response(
                response, "better", "improvement", cfg
            )
        except Exception as exc:  # noqa: BLE001 - keep original on failure
            logger.exception("repair judge call failed")
            return AcceptVerdict(
                better=False,
                reason=f"judge failed: {exc}",
                **_jev_failure_metadata(cfg),
            )
        verdict = AcceptVerdict(
            better=better,
            reason=reason,
            probability=probability,
            threshold=threshold,
            model=model,
        )
    else:
        prompt = (
            f"{REPAIR_JUDGE_PROMPT}\n\nOLD page:\n---\n{old_excerpt}\n---\n\n"
            f"NEW page:\n---\n{new_excerpt}\n---"
        )
        logger.debug("repair judge prompt:\n%s", prompt)
        try:
            verdict = _make_structured_llm(cfg, AcceptVerdict).invoke(prompt)
        except Exception as exc:  # noqa: BLE001 - keep original on failure
            logger.exception("repair judge call failed")
            return AcceptVerdict(better=False, reason=f"judge failed: {exc}")
    logger.info(
        "repair judge verdict: better=%s (%s)", verdict.better, verdict.reason
    )
    return verdict
