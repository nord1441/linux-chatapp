"""System prompt (persona, emotion-tag instruction, date rules, memory instruction) and the time note.

The system prompt must not change between turns: providers cache the unchanged start of a request, so the current
time travels with the last user message instead."""

from ..avatar.emotion import EMOTIONS
from ..character import sanitize_persona

_WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


def current_time(now):
    """e.g. `2026年11月14日（土曜日）14時05分（Asia/Tokyo、UTC+09:00）。ISO形式: 2026-11-14T14:05+09:00`.

    Independent of the process locale. [now] is an aware datetime."""
    off = now.utcoffset()
    total = int(off.total_seconds()) if off is not None else 0
    sign = "+" if total >= 0 else "-"
    hh, mm = divmod(abs(total) // 60, 60)
    offset = f"{sign}{hh:02d}:{mm:02d}"
    zone = now.tzname() or "UTC"
    key = getattr(now.tzinfo, "key", None)  # IANA name when the tzinfo has one
    return (f"{now.year}年{now.month}月{now.day}日（{_WEEKDAYS[now.weekday()]}曜日）{now.hour}時{now.minute:02d}分"
            f"（{key or zone}、UTC{offset}）。ISO形式: {now:%Y-%m-%dT%H:%M}{offset}")


def time_note(now):
    """Goes in front of this turn's user message (not stored, not shown)."""
    return f"[現在の日時: {current_time(now)}]"


def system(character, notion_database_id, tools_available):
    lines = [f"あなたは「{character.display_name}」として会話します。以下があなたの性格と口調です。",
             sanitize_persona(character.persona).strip(),
             "",
             "返事の一番先頭に、そのときの感情を表すタグを `[emotion:xxx]` の形でちょうど1つだけ付けてください。",
             f"タグより前には何も書かないでください。xxx は次のいずれかです: {', '.join(EMOTIONS)}",
             "例: [emotion:joy]こんにちは！",
             "",
             "最後の発言の先頭にある [現在の日時: …] は、アプリが付けたものです。ユーザーの発言ではないので、返事に書き写さないでください。",
             "今日の日付・曜日・時刻はこの現在日時が正しいものです。日付や曜日を答えるときも、「今日」「昨日」「先週」のような言い方を日付にするときも、必ずこの現在日時から計算してください。自分の記憶から今日の日付を推測しないでください。",
             ""]
    if not tools_available:
        lines.append("このモデルでは過去の会話を調べられないので、覚えていないことは正直にそう伝えてください。")
    elif notion_database_id is not None:
        lines.append(f"過去の会話は Notion のデータベース（ID: {notion_database_id}）に記録されています。")
        lines.append("以前の話題について聞かれたら、ツールを使ってこのデータベースを検索してから答えてください。")
        lines.append("日付で検索するときは、この現在日時を基準にし、日付は YYYY-MM-DD の形式で書いてください。")
        lines.append("「確認しますね」「少し待ってください」のような予告だけで返事を終えず、必ず先にツールを呼び、その結果を踏まえた答えまで書いてください。")
    return "\n".join(lines).rstrip()
