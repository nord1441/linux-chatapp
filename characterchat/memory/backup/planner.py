"""Pure comparison of a conversation's local messages with the lines of its backup page (no I/O)."""

from dataclasses import dataclass
from typing import List, Union

from characterchat.chat.repository import MessageRow
from characterchat.memory.backup.transcript import Line, fit_text


@dataclass(frozen=True)
class Nothing:
    """The page agrees with the local history and is not ahead of it."""


@dataclass(frozen=True)
class Append:
    """The page is ahead: the lines after the local history's last message."""
    lines: List[Line]


@dataclass(frozen=True)
class Diverge:
    """Messages from seq `at` on differ; page_tail is the page's side (lines from seq `at`)."""
    at: int
    page_tail: List[Line]


@dataclass(frozen=True)
class Gap:
    """The page's seqs are not 0.. without holes: it cannot be imported (all or nothing)."""


CatchUpPlan = Union[Nothing, Append, Diverge, Gap]


def plan(local: List[MessageRow], page: List[Line]) -> CatchUpPlan:
    """Role, text (as the writer writes it, via fit_text) and time are compared; emotion and llm label are not.
    Local messages are indexed by their seq, never by list position (repository lists are ordered by time/id)."""
    if any(l.seq != i for i, l in enumerate(page)):
        return Gap()
    by_seq = {m.seq: m for m in local}
    n_local = len(local)
    for i in range(min(n_local, len(page))):
        m = by_seq.get(i)
        p = page[i]
        if m is None or m.role != p.role or fit_text(m.text) != p.text or m.created_at != p.created_at:
            return Diverge(i, page[i:])
    return Append(page[n_local:]) if len(page) > n_local else Nothing()
