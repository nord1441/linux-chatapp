"""Pure logic of the backup settings / restore screens (no GTK): validation, fixed texts, result mapping.

Every text here is fixed Japanese: Notion / exception messages are never shown (status_of_error only categorises).
"""

from datetime import datetime

from ..memory import ids
from ..memory.backup import restorer, transcript
from ..memory.backup.writer import SAME_AS_MEMORY
from ..memory.tool_call import PERMANENT

DB_INPUT_ERROR = "NotionのデータベースURLまたはIDを入力してください"
DB_SAME_AS_MEMORY = "このデータベースは記憶用に使われています。バックアップ用には別のデータベースを指定してください"
DB_CHECK_FAILED = "データベースを確認できませんでした。しばらくしてからもう一度お試しください"
DB_SAME_AS_BACKUP = "このデータベースはバックアップ用に使われています。記憶用には別のデータベースを指定してください"
PULL_FAILED = "他の端末の確認に失敗しました。次の確認でやり直します"
PULL_NEVER = "まだ確認していません"
ENABLE_TITLE = "バックアップを始めますか？"
ENABLE_CONFIRM = "始める"

_DB_STATUS = {
    "CHECKING": "確認中…",
    "READY": "データベースを確認しました",
    "TRANSIENT": "確認できませんでした。Notionへの接続（ログイン）と通信状態を確認して、もう一度お試しください",
    "PERMANENT": "データベースに必要な列を追加できませんでした。データベースの共有設定と権限を確認してください",
    "SAME_AS_MEMORY": DB_SAME_AS_MEMORY,
}


def validate_backup_database(raw, memory_db_ids):
    """(ok, message): the input must be a Notion database id/URL and not the memory database's id."""
    pid = ids.normalize(raw)
    if pid is None:
        return False, DB_INPUT_ERROR
    for m in memory_db_ids or ():
        if m and (ids.normalize(m) or m.strip()) == pid:
            return False, DB_SAME_AS_MEMORY
    return True, ""


def validate_memory_database(raw, backup_db_id):
    """(ok, message) for the memory database input: never the backup database."""
    pid = ids.normalize(raw)
    if pid is None:
        return False, DB_INPUT_ERROR
    if backup_db_id and (ids.normalize(backup_db_id) or backup_db_id.strip()) == pid:
        return False, DB_SAME_AS_BACKUP
    return True, ""


def status_of_error(e):
    """The fixed category of a failed ensure step: SAME_AS_MEMORY (the writer's isolation refusal), PERMANENT, TRANSIENT."""
    if getattr(e, "kind", None) == PERMANENT:
        return "SAME_AS_MEMORY" if getattr(e, "message", None) == SAME_AS_MEMORY else "PERMANENT"
    return "TRANSIENT"


def db_status_text(status):
    return _DB_STATUS.get(status, "")


def can_show_enable_confirm(db_id, status, ready_for):
    """The "what will be sent" dialog only appears for a saved database whose check just succeeded."""
    return bool(db_id) and status == "READY" and db_id == ready_for


def import_prompt_text():
    return "過去の会話もバックアップする"


def enable_body_text():
    return "会話の全文が、あなたの Notion のバックアップ用データベースに平文で保存されます。AIはこのデータベースを読めません。"


def not_before_for(include_past, now_ms):
    return 0 if include_past else int(now_ms)


def pending_text(n):
    return f"送信待ち: {n} 件"


def failed_text(n):
    return f"失敗: {n} 件"


def retry_done_text(n):
    return f"{n} 件を再試行に回しました"


def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y/%m/%d %H:%M")


def last_checked_text(ms):
    return PULL_NEVER if ms is None else f"最後に確認: {fmt_time(ms)}"


def importable_text(n):
    return f"取り込める会話: {n} 件（「バックアップから復元」から取り込めます）"


# ---- restore ------------------------------------------------------------------------------------------------------

_REJECT = {
    transcript.Reject.UNKNOWN_VERSION: "この形式のバックアップは、このアプリでは読み込めません",
    transcript.Reject.CORRUPT: "バックアップの内容が壊れているため、取り込めませんでした",
    transcript.Reject.TOO_LARGE: "バックアップが大きすぎるため、取り込めませんでした",
}
_FAILED = "取り込めませんでした。接続を確認して、もう一度お試しください"


def restore_message(result):
    """Fixed text per RestoreResult; None for CharacterRequired (the chooser opens instead)."""
    if isinstance(result, restorer.Imported):
        return "取り込みました"
    if isinstance(result, restorer.AlreadyImported):
        return "すでに取り込み済みです"
    if isinstance(result, restorer.Rejected):
        return _REJECT.get(result.reason, _FAILED)
    if isinstance(result, restorer.CharacterRequired):
        return None
    return _FAILED


def marks_imported(result):
    return isinstance(result, (restorer.Imported, restorer.AlreadyImported))


def choose_character(candidate):
    """The character id to import with when it is unambiguous (exactly one same-name character), else None (ask)."""
    m = candidate.matching_character_ids
    return m[0] if len(m) == 1 else None


def entry_meta(summary):
    return f"最終更新 {fmt_time(summary.updated_at_ms)} ・ {summary.message_count} 件"


def list_error_text(kind):
    if kind == PERMANENT:
        return "バックアップ用データベースを読み込めません。設定を確認してください"
    return "一覧を読み込めませんでした。接続を確認して、もう一度お試しください"


def merge_candidates(existing, new):
    """New page's entries not already listed (by page id), all newest first."""
    known = {c.summary.page_id for c in existing}
    allc = list(existing) + [c for c in new if c.summary.page_id not in known]
    return sorted(allc, key=lambda c: c.summary.updated_at_ms, reverse=True)
