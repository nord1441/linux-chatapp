"""Proposes morphs per emotion from a PMX model's morph names, by keyword (only a starting point for the editor)."""

import re

from .emotion import MorphSpec

PER_EMOTION = 2
FIRST_WEIGHT = 0.8
SECOND_WEIGHT = 0.5

KEYWORDS = [
    ("joy", ["笑顔", "にっこり", "にこり", "ニコ", "笑い", "笑", "喜", "嬉", "smile", "happy", "joy"]),
    ("sad", ["悲", "泣", "涙", "しょんぼり", "落ち込", "sad", "cry", "tear"]),
    ("angry", ["怒", "ぷん", "むっ", "ムッ", "睨", "angry", "mad"]),
    ("surprised", ["驚", "びっくり", "ビックリ", "見開", "目を丸", "surprise", "shock"]),
    ("troubled", ["困", "悩", "不安", "trouble", "worr"]),
    ("shy", ["照", "赤面", "頬染", "はにかみ", "恥", "blush", "shy"]),
]

EXCLUDED = re.compile("まばたき|瞬き|blink|wink|ウィンク|ウインク|lip|リップ|口パク|ハイライト|眼鏡|メガネ|耳|尻尾|髪|服|非表示|消", re.I)
VOWEL = re.compile("^[あいうえおんアイウエオンａ-ｚA-Za-z]$")


def suggest(morph_names):
    scored = {}
    for name in dict.fromkeys(morph_names):
        if not name.strip() or EXCLUDED.search(name) or VOWEL.match(name):
            continue
        lower = name.lower()
        for emotion, words in KEYWORDS:
            rank = next((i for i, w in enumerate(words) if w.lower() in lower), -1)
            if rank >= 0:
                scored.setdefault(emotion, []).append((rank, name))
                break
    out = {}
    for emotion, _ in KEYWORDS:
        if emotion not in scored:
            continue
        best = sorted(scored[emotion], key=lambda x: x[0])[:PER_EMOTION]
        out[emotion] = [MorphSpec(n, FIRST_WEIGHT if i == 0 else SECOND_WEIGHT) for i, (_, n) in enumerate(best)]
    return out
