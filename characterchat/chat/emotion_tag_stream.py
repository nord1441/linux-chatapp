"""Strips a leading `[emotion:xxx]` tag from streamed LLM text (see the Android EmotionTagStream for the contract)."""

from ..avatar.emotion import NEUTRAL, from_tag

PREFIX = "[emotion:"
MAX_VALUE_LENGTH = 32


class EmotionTagStream:
    def __init__(self):
        self._buf = []
        self._decided = False
        self._emotion_emitted = False

    def push(self, chunk):
        """Returns (text, emotion|None)."""
        if self._decided:
            return chunk, self._take_emotion(bool(chunk))
        self._buf.append(chunk)
        out = self._try_decide()
        return out if out is not None else ("", None)

    def finish(self):
        if not self._decided:
            self._decided = True
            text = "".join(self._buf)
            self._buf = []
            return text, self._take_emotion(True)
        return "", None

    def _take_emotion(self, emit):
        if not emit or self._emotion_emitted:
            return None
        self._emotion_emitted = True
        return NEUTRAL

    def _release(self):
        self._decided = True
        text = "".join(self._buf)
        self._buf = []
        return text, self._take_emotion(bool(text))

    def _try_decide(self):
        s = "".join(self._buf)
        start = next((i for i, c in enumerate(s) if not c.isspace()), -1)
        if start < 0:
            return None
        rest = s[start:]
        if len(rest) < len(PREFIX):
            return None if PREFIX.startswith(rest.lower()) else self._release()
        if not rest.lower().startswith(PREFIX):
            return self._release()
        close = rest.find("]", len(PREFIX))
        if close < 0:
            return self._release() if len(rest) - len(PREFIX) > MAX_VALUE_LENGTH else None
        if close - len(PREFIX) > MAX_VALUE_LENGTH:
            return self._release()
        emotion = from_tag(rest[len(PREFIX):close]) or NEUTRAL
        self._decided = True
        self._emotion_emitted = True
        self._buf = []
        return rest[close + 1:], emotion
