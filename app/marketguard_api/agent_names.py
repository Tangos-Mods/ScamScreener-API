from __future__ import annotations

import re
import threading

_MOD_AGENT_PATTERN = re.compile(r"ScamScreener/([^+\s]+)\+(\S+)", re.IGNORECASE)
_VERSION_PATTERN = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}")
_MAX_MOD_AGENTS = 200


class AgentNames:
    """Bounds which mod versions the request metrics tell apart.

    The metrics keep one counter and one database row per version a client claims
    to have. Everything but plausible versions, and more than a few hundred of
    them, is counted without its name.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._known: set[str] = set()

    def bounded(self, user_agent: str) -> str:
        match = _MOD_AGENT_PATTERN.match(user_agent.strip())
        if match is None:
            # Every other client falls into one of a few fixed groups.
            return user_agent
        if not all(_VERSION_PATTERN.fullmatch(version) for version in match.groups()):
            return "unrecognised"
        name = match.group(0).lower()
        with self._lock:
            if name not in self._known:
                if len(self._known) >= _MAX_MOD_AGENTS:
                    return "unrecognised"
                self._known.add(name)
        return user_agent
