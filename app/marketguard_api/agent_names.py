from __future__ import annotations

import re
import threading

from app.training_hub.http.live_api_metrics import OTHER_ENTRY, classify_agent

_MOD_AGENT_PATTERN = re.compile(r"ScamScreener/([^+\s]+)\+(\S+)", re.IGNORECASE)
_VERSION_PATTERN = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}")
_MAX_AGENTS_PER_KIND = 200
_OTHER = OTHER_ENTRY[1]


class AgentNames:
    """Bounds which clients the request metrics tell apart.

    The metrics keep one counter and one database row per name a client gives
    itself. Implausible mod versions, and everything after the first few hundred
    names, is counted as "Other". Mod versions have a limit of their own, so
    that made-up names of other clients cannot push them out.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mods: set[str] = set()
        self._others: set[str] = set()

    def bounded(self, user_agent: str) -> str:
        match = _MOD_AGENT_PATTERN.match(user_agent.strip())
        if match is not None and not all(_VERSION_PATTERN.fullmatch(version) for version in match.groups()):
            return _OTHER
        agent = classify_agent(user_agent)
        known = self._others if match is None else self._mods
        name = agent.lower()
        with self._lock:
            if name not in known:
                if len(known) >= _MAX_AGENTS_PER_KIND:
                    return _OTHER
                known.add(name)
        return agent
