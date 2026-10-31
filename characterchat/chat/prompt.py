"""System prompt: persona, emotion-tag instruction, memory instruction."""

from ..avatar.emotion import EMOTIONS
from ..character import sanitize_persona


def system(character, notion_database_id, tools_available):
    lines = [f"あなたは「{character.display_name}」として会話します。以下があなたの性格と口調です。",
             sanitize_persona(character.persona).strip(),
             "",
             "返事の一番先頭に、そのときの感情を表すタグを `[emotion:xxx]` の形でちょうど1つだけ付けてください。",
             f"タグより前には何も書かないでください。xxx は次のいずれかです: {', '.join(EMOTIONS)}",
             "例: [emotion:joy]こんにちは！",
             ""]
    if not tools_available:
        lines.append("このモデルでは過去の会話を調べられないので、覚えていないことは正直にそう伝えてください。")
    elif notion_database_id is not None:
        lines.append(f"過去の会話は Notion のデータベース（ID: {notion_database_id}）に記録されています。")
        lines.append("以前の話題について聞かれたら、ツールを使ってこのデータベースを検索してから答えてください。")
        lines.append("「確認しますね」「少し待ってください」のような予告だけで返事を終えず、必ず先にツールを呼び、その結果を踏まえた答えまで書いてください。")
    return "\n".join(lines).rstrip()
