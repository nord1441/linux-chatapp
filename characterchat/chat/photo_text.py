"""Text stand-in for photos that are not sent as images."""


def placeholder(count, text):
    if count == 0:
        return text
    if not text:
        return f"[写真{count}枚]"
    return f"[写真{count}枚] {text}"
