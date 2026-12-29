"""Shared tqdm progress-bar helpers for the pipeline stages.

Bars are transient display objects: they are not part of the
checkpointed pipeline state and are simply rebuilt from it, so a
resumed run shows the correct position again. The repair and extraction
pipelines share :class:`StageBars` from this module; the conversion
pipeline keeps its own bar logic in ``pdf_parser/pipeline.py``.
"""

from tqdm import tqdm


class StageBars:
    """A transient queue + item pair of tqdm bars, rebuilt from state.

    Parameters
    ----------
    queue_desc : str
        Description of the outer bar (e.g. "Catalogs").
    queue_unit : str
        Unit of the outer bar (e.g. "catalog").
    item_unit : str
        Unit of the inner bar (e.g. "page").
    """

    def __init__(self, queue_desc: str, queue_unit: str, item_unit: str):
        self._queue_desc = queue_desc
        self._queue_unit = queue_unit
        self._item_unit = item_unit
        self._queue_bar: tqdm | None = None
        self._item_bar: tqdm | None = None

    def sync(
        self,
        *,
        queue_total: int,
        queue_done: int,
        item_total: int = 0,
        item_done: int = 0,
        item_desc: str = "",
    ) -> None:
        """Create or update the bars from the current counters.

        The outer bar shows only for queues of more than one entry; the
        inner bar is recreated whenever its total or description
        changes.

        Parameters
        ----------
        queue_total, queue_done : int
            Outer bar totals (e.g. catalogs in the queue).
        item_total, item_done : int, optional
            Inner bar totals (e.g. pages of the current catalog); 0
            hides the inner bar.
        item_desc : str, optional
            Inner bar description (e.g. the current catalog name).
        """
        if queue_total > 1:
            if self._queue_bar is None or self._queue_bar.total != queue_total:
                self._queue_bar = tqdm(
                    total=queue_total,
                    desc=self._queue_desc,
                    unit=self._queue_unit,
                )
            self._queue_bar.n = min(queue_done, queue_total)
            self._queue_bar.refresh()
        if item_total > 0:
            if (
                self._item_bar is None
                or self._item_bar.total != item_total
                or self._item_bar.desc != item_desc
            ):
                if self._item_bar is not None:
                    self._item_bar.close()
                self._item_bar = tqdm(
                    total=item_total,
                    desc=item_desc,
                    unit=self._item_unit,
                    leave=False,
                )
            self._item_bar.n = min(item_done, item_total)
            self._item_bar.refresh()

    def close(self) -> None:
        """Close any open bars."""
        for bar in (self._item_bar, self._queue_bar):
            if bar is not None:
                bar.close()
        self._queue_bar = self._item_bar = None
