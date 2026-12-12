from __future__ import annotations

from typing import Literal

from divanarr.models import ExternalIds


def episode_key(show_title_id: str, season: int, episode: int) -> str:
    return f"{show_title_id}|S{season:02d}E{episode:02d}"


class TitleIndex:
    """Union-find over ID tokens; tokens sharing any ID end up in one title group."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._canonical: dict[str, str] | None = None

    def _find(self, token: str) -> str:
        root = token
        while self._parent[root] != root:
            root = self._parent[root]
        node = token
        while self._parent[node] != root:
            next_node = self._parent[node]
            self._parent[node] = root
            node = next_node
        return root

    def _union(self, a: str, b: str) -> None:
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            self._parent[rb] = ra

    def add(self, ids: ExternalIds, namespace: Literal["movie", "show"]) -> None:
        tokens = sorted(ids.tokens(namespace))
        for token in tokens:
            self._parent.setdefault(token, token)
        for token in tokens[1:]:
            self._union(tokens[0], token)
        self._canonical = None

    def freeze(self) -> None:
        smallest: dict[str, str] = {}
        for token in self._parent:
            root = self._find(token)
            if root not in smallest or token < smallest[root]:
                smallest[root] = token
        self._canonical = {token: smallest[self._find(token)] for token in self._parent}

    def title_id(self, ids: ExternalIds, namespace: Literal["movie", "show"]) -> str | None:
        if self._canonical is None:
            raise RuntimeError("TitleIndex.freeze() must be called before title_id()")
        tokens = ids.tokens(namespace)
        if not tokens:
            return None
        known = [self._canonical[t] for t in tokens if t in self._canonical]
        if known:
            return min(known)
        return min(tokens)
