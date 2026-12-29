"""The first level of the session list: one group per character."""


def group_sessions(sessions, names):
    """[(character_id, name, sessions)] for [sessions] given newest first, so groups come out in order of latest
    activity. Sessions of deleted characters (not in [names]) share one group: character_id and name are None."""
    groups = {}
    for s in sessions:
        groups.setdefault(s.character_id if s.character_id in names else None, []).append(s)
    return [(cid, names.get(cid), rows) for cid, rows in groups.items()]
