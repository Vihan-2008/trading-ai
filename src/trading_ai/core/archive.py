"""Archived paper rows (a book that was reset or removed by its owner).

A reset or removal never deletes trade history: the ledger moves the book's rows to an archive id,
`~<control id>:<book id>`, in the same tables. Ids are kept, so no order, fill or protective-order id is ever
reused (SQLite would reuse the highest id of a deleted row, and the real-money executor reads fills by id).
Every reader that lists rows across books must leave archived rows out with `not_archived`.
"""

from __future__ import annotations

from typing import Any

ARCHIVE_MARK = "~"


def archive_id(control_id: int, book_id: str) -> str:
    """The id a reset or removed book's rows move to. Fits String(24) for every paper book id."""
    out = f"{ARCHIVE_MARK}{control_id}:{book_id}"
    if len(out) > 24:
        raise ValueError(f"archive id too long: {out}")
    return out


def is_archived(book_id: str | None) -> bool:
    return bool(book_id) and str(book_id).startswith(ARCHIVE_MARK)


def not_archived(column: Any) -> Any:
    """SQL condition: the row belongs to a book in use (not an archived one)."""
    return ~column.startswith(ARCHIVE_MARK)
