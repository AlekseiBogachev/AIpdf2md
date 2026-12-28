"""Text helpers shared across pipeline stages.

Small, dependency-free text utilities used both by the PDF judge and by
the JSON extractor (for example :func:`truncate_excerpt`).
"""


def truncate_excerpt(text: str, max_chars: int) -> str:
    """Truncate a page text symmetrically for an LLM prompt.

    Texts longer than ``max_chars`` are cut in the middle; the cut is
    marked explicitly so the judge does not treat it as missing content.
    ``max_chars`` is a source-text budget rather than a strict output
    length: the marker is added in addition to the retained head and
    tail. ``max_chars <= 0`` disables truncation.

    Parameters
    ----------
    text : str
        The page text to shorten.
    max_chars : int
        Approximate source-text budget; 0 or negative disables
        truncation. The added omission marker is not included in this
        budget.

    Returns
    -------
    str
        The (possibly shortened) excerpt.
    """
    if 0 < max_chars < len(text):
        half = max_chars // 2
        return (
            text[:half]
            + "\n<<< MIDDLE OF THE PAGE OMITTED FOR LENGTH >>>\n"
            + text[-half:]
        )
    return text
