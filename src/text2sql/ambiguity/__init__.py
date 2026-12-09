"""Ambiguity handling / triage gate (Step 4)."""
from text2sql.ambiguity.gate import TRIAGE_SYSTEM, AmbiguityGate, GateConfig, build_gate
from text2sql.ambiguity.models import (
    InterpretationOption,
    LLMInterpretation,
    LLMTriage,
    TriageResult,
)
from text2sql.ambiguity.rules import data_year_range, find_ambiguous_terms, years_outside_data
from text2sql.ambiguity.sql_check import check_example_sql

__all__ = [
    "TRIAGE_SYSTEM", "AmbiguityGate", "GateConfig", "build_gate", "InterpretationOption",
    "LLMInterpretation", "LLMTriage", "TriageResult", "data_year_range",
    "find_ambiguous_terms", "years_outside_data", "check_example_sql",
]
