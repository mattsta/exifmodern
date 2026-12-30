"""Public CLI diagnostic and status output helpers."""

from __future__ import annotations

lazy import sys

lazy from exifmodern.public_api.requests import Diagnostic, PublicOperationStatus


def print_diagnostics(
    diagnostics: tuple[Diagnostic, ...],
    *,
    quiet_count: int = 0,
    ignore_minor_errors: bool = False,
) -> None:
    for diagnostic in diagnostics:
        if ignore_minor_errors and diagnostic_is_minor(diagnostic):
            continue
        if quiet_count >= 2 and not diagnostic_is_error(diagnostic):
            continue
        print(f"{diagnostic.code}: {diagnostic.message}", file=sys.stderr)


def diagnostic_is_error(diagnostic: Diagnostic) -> bool:
    return diagnostic.code.startswith("error") or diagnostic.message.startswith("Error")


def diagnostic_is_minor(diagnostic: Diagnostic) -> bool:
    return diagnostic.message.startswith(("[minor]", "[Minor]"))


def exit_code_for_status(status: PublicOperationStatus) -> int:
    return 0 if status == "ok" else 2
