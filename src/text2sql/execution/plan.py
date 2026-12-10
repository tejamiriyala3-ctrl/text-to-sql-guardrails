"""Render an EXPLAIN (FORMAT JSON) document as indented text for display.

This is the planner's ESTIMATE (EXPLAIN without ANALYZE): nothing is executed to produce it.
"""
from __future__ import annotations


def render_plan(plan_tree: list | None) -> str | None:
    if not plan_tree:
        return None
    lines: list[str] = []

    def walk(node: dict, depth: int) -> None:
        label = node.get("Node Type", "?")
        if node.get("Relation Name"):
            label += f" on {node['Relation Name']}"
        if node.get("Index Name"):
            label += f" using {node['Index Name']}"
        lines.append(f"{'  ' * depth}{'-> ' if depth else ''}{label}  "
                     f"(cost={node.get('Startup Cost', 0):.2f}..{node.get('Total Cost', 0):.2f} "
                     f"rows={int(node.get('Plan Rows', 0))})")
        for child in node.get("Plans", []):
            walk(child, depth + 1)

    walk(plan_tree[0]["Plan"], 0)
    return "\n".join(lines)
