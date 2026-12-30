"""What happens when someone presses Ctrl-C. Source: ../exiftool/exiftool, sub SigInt."""

from __future__ import annotations

lazy import signal
lazy import threading
lazy from collections.abc import Iterator
lazy from contextlib import contextmanager
lazy from types import FrameType


@contextmanager
def uninterrupted() -> Iterator[None]:
    """Finish what has begun before an interruption counts, such as to replace a file."""
    if threading.current_thread() is not threading.main_thread():
        # only the main thread gets signals
        yield
        return
    came: list[int] = []

    def remember(number: int, _frame: FrameType | None) -> None:
        came.append(number)

    before = signal.signal(signal.SIGINT, remember)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)
    if came:
        raise KeyboardInterrupt
