"""Backup transcript types. Minimal for now; Task 3 replaces SyncLine with the full Line (adds prev_hash)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SyncLine:
    seq: int
    role: str
    text: str
    emotion: str
    created_at: int
    llm_label: str = None
