"""历史表读写。"""

from __future__ import annotations

from pyefcore.store.repository import (
    MIGRATION_ID_LENGTH,
    PRODUCT_VERSION_LENGTH,
    HistoryRepository,
    repository_for,
)

__all__ = [
    "MIGRATION_ID_LENGTH",
    "PRODUCT_VERSION_LENGTH",
    "HistoryRepository",
    "repository_for",
]
