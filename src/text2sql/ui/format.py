"""Pure presentation helpers for the UI (testable without Streamlit)."""
from __future__ import annotations

from typing import Any

import pandas as pd

BAND = {
    "high": ("HIGH confidence", "success"),
    "medium": ("MEDIUM confidence: check before relying on it", "warning"),
    "low": ("LOW confidence: something looks wrong", "error"),
    "unknown": ("Confidence could not be computed", "warning"),
}
VOTE = {
    "strong_support": "supports", "weak_support": "weakly supports", "neutral": "neutral (no information)",
    "missing": "missing (could not be checked)", "weak_contradicts": "weakly contradicts", "contradicts": "contradicts",
}
SIGNAL = {"syntax": "SQL parses and compiles", "verification": "SQL answers the question (back-translation)",
          "sanity": "result is plausible", "agreement": "an independent second query agrees",
          "coverage": "tables fit the question", "repairs": "needed no repair"}


def band_label(band: str | None) -> tuple[str, str]:
    return BAND.get(band or "unknown", BAND["unknown"])


def signal_rows(confidence: dict[str, Any] | None) -> list[dict[str, str]]:
    if not confidence:
        return []
    return [{"signal": SIGNAL.get(s["signal"], s["signal"]), "evidence": VOTE.get(s["vote"], s["vote"]), "detail": s.get("detail", "")}
            for s in confidence.get("signals", [])]


def unique_names(names: list[str]) -> list[str]:
    """`SELECT a.id, b.id` has two columns called id; a DataFrame with duplicate names is awkward to sort and select."""
    seen: dict[str, int] = {}
    out = []
    for n in names:
        seen[n] = seen.get(n, 0) + 1
        out.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
    return out


def results_frame(resp: dict[str, Any]) -> pd.DataFrame:
    cols = unique_names([c["name"] for c in resp.get("columns", [])])
    return pd.DataFrame(resp.get("rows", []), columns=cols or None)


def history_label(item: dict[str, Any]) -> str:
    text = item.get("question") or "(edited SQL)"
    mark = {"correct": "+", "incorrect": "-"}.get(item.get("verdict") or "", " ")
    band = (item.get("confidence_band") or item.get("outcome") or "?")[:6]
    return f"[{mark}] {text[:48]}{'...' if len(text) > 48 else ''}  ({band})"


def shown_sql(resp: dict[str, Any]) -> str:
    return resp.get("sql_generated") or resp.get("sql_executed") or ""
