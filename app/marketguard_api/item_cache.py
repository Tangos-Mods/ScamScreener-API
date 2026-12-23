from __future__ import annotations

from hashlib import blake2b

from .item_keys import AuctionItem, resolve_item

# Far above one auction house (~50k listings), so it only takes effect while refreshes keep failing half way.
_MAX_ENTRIES = 250_000


class CachedItemResolver:
    """Decodes every item payload only once while it stays listed.

    Most listings are the same as a minute ago, and decoding their NBT payloads
    is by far the most expensive part of a refresh.
    """

    def __init__(self) -> None:
        # Entries of the last complete refresh, and those the running one has used so far.
        self._known: dict[bytes, AuctionItem | None] = {}
        self._seen: dict[bytes, AuctionItem | None] = {}
        # ~45k listings consist of a few thousand different items; keep each of those once.
        self._shared: dict[AuctionItem, AuctionItem] = {}

    def resolve(self, item_bytes: str, item_name: str) -> AuctionItem | None:
        # The name is part of the key because it decides whether a pet counts as level 100.
        digest = blake2b(f"{item_bytes}\n{item_name}".encode("utf-8", "surrogatepass"), digest_size=16).digest()
        if digest in self._seen:
            return self._seen[digest]
        if digest in self._known:
            item = self._known[digest]
        else:
            item = resolve_item(item_bytes, item_name)
            if item is not None:
                item = self._shared.setdefault(item, item)
        if len(self._seen) < _MAX_ENTRIES:
            self._seen[digest] = item
        return item

    def finish_refresh(self) -> None:
        """Forget the listings that the refresh which has just completed did not contain."""
        self._known, self._seen = self._seen, {}
        self._shared = {item: item for item in self._known.values() if item is not None}
