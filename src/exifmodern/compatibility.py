"""The version of ExifModern, and that of ExifTool which it follows."""

from __future__ import annotations

# the same as in pyproject.toml. To ask importlib.metadata for it takes longer than all of -ver
VERSION = "0.3.1"
# text, because 13.72 as a number loses its last digit
EXIFTOOL_COMPATIBILITY_VERSION = "13.72"
