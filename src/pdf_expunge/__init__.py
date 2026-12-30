"""Take content out of PDFs for good, and check that it is gone."""

from .check import still_readable
from .errors import (
    BoxError,
    HiddenDataError,
    PasswordNeededError,
    PdfExpungeError,
    StillReadableError,
    UnreadablePdfError,
)
from .redaction import PageReport, Redaction, Report, redact

__all__ = [
    "BoxError",
    "HiddenDataError",
    "PageReport",
    "PasswordNeededError",
    "PdfExpungeError",
    "Redaction",
    "Report",
    "StillReadableError",
    "UnreadablePdfError",
    "redact",
    "still_readable",
]
