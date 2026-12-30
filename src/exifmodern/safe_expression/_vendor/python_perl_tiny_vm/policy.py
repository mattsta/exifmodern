"""Resource limits and host-access policy applied while a program runs."""

from __future__ import annotations

from exifmodern.safe_expression._vendor.python_perl_tiny_vm.safe_expression.records import dataclass


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """Bounds on what one evaluation may consume.

    ``max_steps``
        Instruction budget. Large strings and lists are charged extra steps in
        proportion to their size, so the budget also bounds copying work.
    ``max_string_length``
        Longest string, in characters, the VM will build.
    ``max_list_length``
        Longest list the VM will build.
    ``allow_host_lookups``
        Whether ``getpwuid`` / ``getgrgid`` may consult the host account database.
        When false they return ``undef``, as they do for unknown ids.

    ``require_context``
        Whether reading an unsupplied ``$$self{Field}`` is an error. By default it is
        ``undef``, as for any missing hash key. Turn this on when the inputs may be
        incomplete and ``undef`` would silently select the wrong branch. Fields the
        program itself may assign are exempt.

    ``byte_strings``
        Whether each character stands for a byte, as in Perl code that reads files. Then
        ``\\w``, ``\\s``, ``/i``, ``uc`` and ``lc`` know only the letters and spaces of ASCII.

    Regular-expression matching runs inside Python's :mod:`re` engine and cannot be
    interrupted, so these limits do not bound a pathological pattern. See SECURITY.md.
    """

    max_steps: int = 1_000_000
    max_string_length: int = 16 * 1024 * 1024
    max_list_length: int = 1_000_000
    allow_host_lookups: bool = True
    require_context: bool = False
    byte_strings: bool = False

    def __post_init__(self) -> None:
        for name in ("max_steps", "max_string_length", "max_list_length"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")


DEFAULT_POLICY = ExecutionPolicy()
