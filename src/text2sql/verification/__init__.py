"""SQL-to-question verification (Step 9): back-translate the SQL blind, compare with the question."""
from text2sql.verification.facts import QuestionFacts, SQLFacts, check_facts, question_facts, sql_facts
from text2sql.verification.models import (
    BackTranslation, JudgeVerdict, Mismatch, VerificationResult, VerifierConfig, load_verifier_config,
)
from text2sql.verification.verifier import SQLVerifier, build_verifier, decide, needs_judge

__all__ = [
    "QuestionFacts", "SQLFacts", "check_facts", "question_facts", "sql_facts",
    "BackTranslation", "JudgeVerdict", "Mismatch", "VerificationResult", "VerifierConfig",
    "load_verifier_config", "SQLVerifier", "build_verifier", "decide", "needs_judge",
]
