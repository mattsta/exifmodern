"""Run compiled ExifTool expressions."""

from __future__ import annotations

lazy import sys

lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.disassembler import (
    walk_instructions,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.errors import (
    SafeExpressionLimitError,
    SafeExpressionUnsupportedError,
    SafeExpressionVmError,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.bytecode import (
    ArrayReferenceValue,
    ContextUpdate,
    DynamicContextPathSegment,
    FoundTagUpdate,
    HashReferenceEntry,
    HashReferenceValue,
    InputName,
    LoadContextPath,
    LoadInput,
    SafeExpressionProgram,
    SafeExpressionResult,
    ScalarReferenceValue,
    StaticContextPathSegment,
    VmInputs,
    VmInstruction,
    VmScalar,
    VmValue,
    context_path_input_name,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression_context import (
    apply_context_updates,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression_vm import (
    perl_string,
    perl_truthy,
)
lazy from exifmodern.safe_expression._vendor.python_perl_tiny_vm.vm.convert import (
    EvaluateInputs,
    EvaluateInputValue,
)

__all__ = [
    "ArrayReferenceValue",
    "ContextUpdate",
    "DynamicContextPathSegment",
    "EvaluateInputValue",
    "EvaluateInputs",
    "FoundTagUpdate",
    "HashReferenceEntry",
    "HashReferenceValue",
    "InputName",
    "LoadContextPath",
    "LoadInput",
    "SafeExpressionLimitError",
    "SafeExpressionProgram",
    "SafeExpressionResult",
    "SafeExpressionUnsupportedError",
    "SafeExpressionVmError",
    "ScalarReferenceValue",
    "StaticContextPathSegment",
    "VmInputs",
    "VmInstruction",
    "VmScalar",
    "VmValue",
    "apply_context_updates",
    "context_path_input_name",
    "perl_string",
    "perl_text",
    "perl_truthy",
    "walk_instructions",
]

# Perl's names for operating systems, where they differ from Python's.
_PERL_OS_NAMES = {"win32": "MSWin32"}
# ExifTool always has these variables in scope when it evaluates an expression.
_AMBIENT_INPUTS: dict[str, EvaluateInputValue] = {
    "$self": HashReferenceValue(()),
    "$byte_order": "MM",
    "$tag": None,
    "$tagInfo": HashReferenceValue(()),
    # Perl's own variable. No code of ExifTool sets it for an expression.
    "$_": None,
    "$^O": _PERL_OS_NAMES.get(sys.platform, sys.platform),
    # Source: ../exiftool/lib/Image/ExifTool/H264.pm, %convMake.
    "$Image::ExifTool::H264::convMake": {
        str(0x0103): "Panasonic",
        str(0x0108): "Sony",
        str(0x1011): "Canon",
        str(0x1104): "JVC",
    },
    # Source: ../exiftool/lib/Image/ExifTool/Nikon.pm, %nikonTextEncoding.
    "$Image::ExifTool::Nikon::nikonTextEncoding": {"0": "n/a", "1": "UTF8", "2": "UTF16"},
}


def perl_text(value: VmValue) -> str:
    """Render a result for output, as ExifTool does.

    Lists are joined with spaces and references are followed. Scalars print as Perl prints
    them: comparison results as ``1`` or nothing, and numbers with 15 significant digits.
    """
    if isinstance(value, list):
        return " ".join(perl_text(item) for item in value)
    if isinstance(value, ArrayReferenceValue):
        return " ".join(perl_text(item) for item in value.values)
    if isinstance(value, ScalarReferenceValue):
        return perl_text(value.value)
    if isinstance(value, HashReferenceValue):
        return ""
    return perl_string(value)
