"""Join graph over declared FKs + curated hints, and the bridge-table closure.

Why: similarity search finds the tables a question *mentions*, but a valid query also
needs the tables that *connect* them. "Reviews by VIP customers for Camping products"
mentions reviews, customers and categories; joining reviews to categories needs products.
"""
from __future__ import annotations

from collections import deque

from text2sql.prompt.models import SemanticLayer
from text2sql.schema.models import SchemaInfo


class JoinGraph:
    def __init__(self, schema: SchemaInfo, layer: SemanticLayer, use_hints: bool = True):
        self.adj: dict[str, set[str]] = {t.name: set() for t in schema.tables}
        for t in schema.tables:
            for fk in t.foreign_keys:
                self._link(t.name, fk.ref_table)
        if use_hints:
            for hint in layer.join_hints:
                self._link(hint.left.split(".")[0], hint.right.split(".")[0])

    def _link(self, a: str, b: str) -> None:
        if a in self.adj and b in self.adj and a != b:  # self-references add nothing
            self.adj[a].add(b)
            self.adj[b].add(a)

    def bridge_tables(self, selected: set[str]) -> set[str]:
        """Tables to ADD so the selected tables are connected (greedy approximation of a
        minimum connecting tree). Deterministic: everything is visited in sorted order.
        Tables with no path to the rest are left as they are."""
        targets = sorted(t for t in selected if t in self.adj)
        if len(targets) < 2:
            return set()
        tree = {targets[0]}
        remaining = set(targets[1:])
        added: set[str] = set()
        while remaining:
            path = self._nearest_path(tree, remaining)
            if path is None:
                break  # the rest are unreachable (disconnected graph)
            for node in path:
                tree.add(node)
                if node not in selected:
                    added.add(node)
            remaining -= tree
        return added

    def _nearest_path(self, sources: set[str], targets: set[str]) -> list[str] | None:
        """Multi-source BFS from the current tree to the closest remaining target."""
        parent: dict[str, str | None] = {s: None for s in sorted(sources)}
        queue = deque(sorted(sources))
        while queue:
            node = queue.popleft()
            if node in targets:
                path = [node]
                while parent[path[-1]] is not None:
                    path.append(parent[path[-1]])
                return path
            for nxt in sorted(self.adj[node]):
                if nxt not in parent:
                    parent[nxt] = node
                    queue.append(nxt)
        return None
