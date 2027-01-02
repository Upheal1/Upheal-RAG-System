"""Index statistics that need neither chromadb nor the embedding model in memory."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from services.shared.logging import get_logger

logger = get_logger(__name__)

_COUNT_SQL = """
SELECT COUNT(*)
FROM embeddings e
JOIN segments s ON e.segment_id = s.id
JOIN collections c ON s.collection = c.id
WHERE c.name = ?
"""


def count_indexed_documents(chroma_path: str) -> int:
    """
    Count documents in the configured collection of an on-disk Chroma index.

    Returns 0 when the index or the collection is missing, which is exactly when
    retrieval cannot work.
    """
    db_file = Path(chroma_path).resolve() / "chroma.sqlite3"
    collection = os.environ.get("UPHEAL_CHROMA_COLLECTION", "clinical_rag_mini")
    try:
        with closing(sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True)) as db:
            return int(db.execute(_COUNT_SQL, (collection,)).fetchone()[0])
    except sqlite3.Error as e:
        logger.warning("knowledge_base.count_failed", error=str(e))
        return 0
