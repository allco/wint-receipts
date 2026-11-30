"""Every receipt uploaded to Wint, one JSON line each, never rewritten.

Survives deleted session files: when a PDF is opened again, its pages that are in the ledger are
shown as uploaded. It also catches the same receipt in a different scan (same date and amount).
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

_lock = threading.Lock()


class Entry(BaseModel):
    ts: str
    pdf_sha256: str
    pdf: str
    page: int  # 0-based
    client_id: str
    wint_receipt_id: int
    date: str | None
    amount: float | None
    currency: str
    supplier: str = ""
    org: str = ""


class Cancellation(BaseModel):
    ts: str
    cancelled_receipt_id: int


class Ledger:
    def __init__(self, path: Path):
        self.path = path

    def _lines(self) -> list[str]:
        try:
            return self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []

    def entries(self) -> list[Entry]:
        """Uploads whose receipt hasn't been cancelled since."""
        out, cancelled = [], self.cancelled_ids()
        for line in self._lines():
            try:
                e = Entry.model_validate_json(line)
            except ValueError:
                continue  # a cancellation, or a damaged line that shouldn't hide the others
            if e.wint_receipt_id not in cancelled:
                out.append(e)
        return out

    def cancelled_ids(self) -> set[int]:
        out = set()
        for line in self._lines():
            if "cancelled_receipt_id" in line:
                try:
                    out.add(Cancellation.model_validate_json(line).cancelled_receipt_id)
                except ValueError:
                    continue
        return out

    def add_cancellation(self, receipt_id: int) -> None:
        c = Cancellation(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), cancelled_receipt_id=receipt_id)
        with _lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(c.model_dump_json() + "\n")

    def add(self, **fields) -> Entry:
        entry = Entry(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields)
        with _lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(entry.model_dump_json() + "\n")
        return entry

    def for_page(self, pdf_sha256: str, page: int) -> Entry | None:
        return next((e for e in reversed(self.entries()) if e.pdf_sha256 == pdf_sha256 and e.page == page), None)

    def same_receipt(self, date: str | None, amount: float | None, exclude_client_id: str = "") -> list[Entry]:
        """Uploads with the same date and amount (another scan of the same receipt, typically)."""
        if not date or amount is None:
            return []
        return [e for e in self.entries() if e.date == date and e.amount is not None
                and abs(e.amount - amount) < 0.005 and e.client_id != exclude_client_id]
