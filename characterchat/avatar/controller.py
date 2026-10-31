"""Emotion -> avatar commands (morph overrides with a 0.3 s crossfade, optional one-shot action VMD)."""

FADE = 0.3


class AvatarController:
    def __init__(self, port):
        self.port = port

    def apply(self, character, emotion):
        """Always clears the previous emotion's morphs first, then applies the new emotion's mapping (if any)."""
        self.port.clear_morphs(FADE)
        action = character.emotion_map.get(emotion)
        if action is None:
            return
        for m in action.morphs:
            self.port.set_morph(m.name, m.weight, FADE)
        if action.action_vmd:
            self.port.play_action(action.action_vmd, FADE)
