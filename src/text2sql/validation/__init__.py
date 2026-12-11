"""Multi-query validation (Step 11): an independent second query, compared with the first."""
from text2sql.validation.models import (  # noqa: I001  (models first: other packages import it early)
    AgreementReport, ValidationConfig, load_validation_config,
)
from text2sql.validation.compare import Comparison, ResultInput, cell_eq, compare_results, norm, num_eq
from text2sql.validation.structure import complexity, shape, signature
from text2sql.validation.alternative import APPROACH, AlternativeGenerator
from text2sql.validation.validator import MultiQueryValidator, skipped_report

__all__ = [
    "AgreementReport", "ValidationConfig", "load_validation_config", "Comparison", "ResultInput", "cell_eq",
    "compare_results", "norm", "num_eq", "complexity", "shape", "signature", "APPROACH", "AlternativeGenerator",
    "MultiQueryValidator", "skipped_report",
]
