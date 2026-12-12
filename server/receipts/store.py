"""SQLite store for receipts. One row per receipt, stored as its JSON."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from server.receipts.model import Receipt

DEFAULT_DB_PATH = "./data/receipts.db"


class ReceiptNotFound(KeyError):
    def __init__(self, receipt_id: str):
        super().__init__(receipt_id)
        self.receipt_id = receipt_id

    def __str__(self) -> str:
        return f"receipt not found: {self.receipt_id}"


class ReceiptStore:
    def __init__(self, path: str | None = None):
        if path is None:
            path = os.environ.get("SPENDPROOF_DB_PATH") or DEFAULT_DB_PATH
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS receipts ("
                " id TEXT PRIMARY KEY,"
                " data TEXT NOT NULL,"
                " created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ")"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def save(self, receipt: Receipt) -> None:
        """Insert a receipt. Receipts are immutable: saving an existing id raises ValueError."""
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO receipts (id, data) VALUES (?, ?)",
                    (receipt.id, receipt.model_dump_json()),
                )
        except sqlite3.IntegrityError as e:
            raise ValueError(f"receipt already exists: {receipt.id}") from e

    def get(self, receipt_id: str) -> Receipt:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT data FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if row is None:
            raise ReceiptNotFound(receipt_id)
        return Receipt.model_validate_json(row[0])

    def list_by_ids(self, ids: list[str]) -> list[Receipt]:
        """Return the receipts in the order requested. Raises ReceiptNotFound for the first missing id."""
        unique = list(dict.fromkeys(ids))
        found: dict[str, Receipt] = {}
        with closing(self._connect()) as conn:
            # Chunk to stay under SQLite's bound-parameter limit.
            for i in range(0, len(unique), 500):
                chunk = unique[i : i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT id, data FROM receipts WHERE id IN ({placeholders})", chunk
                ).fetchall()
                for rid, data in rows:
                    found[rid] = Receipt.model_validate_json(data)
        for rid in ids:
            if rid not in found:
                raise ReceiptNotFound(rid)
        return [found[rid] for rid in ids]


_store: ReceiptStore | None = None


def get_store() -> ReceiptStore:
    global _store
    if _store is None:
        _store = ReceiptStore()
    return _store
