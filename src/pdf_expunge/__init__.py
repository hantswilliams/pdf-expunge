"""Take content out of PDFs for good, and check that it is gone."""

from .check import still_readable
from .errors import (
    BoxError,
    HiddenDataError,
    LabelError,
    PasswordNeededError,
    PdfExpungeError,
    StillReadableError,
    UnreadablePdfError,
)
from .fonts import draws_with_builtin_fonts, use_builtin_fonts
from .redaction import PageReport, Redaction, Report, redact

__all__ = [
    "BoxError",
    "HiddenDataError",
    "LabelError",
    "PageReport",
    "PasswordNeededError",
    "PdfExpungeError",
    "Redaction",
    "Report",
    "StillReadableError",
    "UnreadablePdfError",
    "draws_with_builtin_fonts",
    "redact",
    "still_readable",
    "use_builtin_fonts",
]
