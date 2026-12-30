"""PDF redaction tools. This release only checks a PDF; it removes nothing."""

from .check import still_readable

__all__ = ["still_readable"]
