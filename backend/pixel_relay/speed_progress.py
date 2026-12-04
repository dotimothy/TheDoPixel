from __future__ import annotations

import time
from collections.abc import Callable

SpeedProgress = Callable[[str, int | None, int | None, float | None], None]


def speed_phase(
    progress: SpeedProgress | None, phase: str, size: int
) -> Callable[[int, int], None] | None:
    """Report measured bytes and the average throughput for a transfer phase."""
    if progress is None:
        return None
    started = time.monotonic()
    last_update = started
    last_bytes = 0
    progress(phase, 0, size, None)

    def update(transferred: int, _total: int) -> None:
        nonlocal last_update, last_bytes
        transferred = min(transferred, size)
        now = time.monotonic()
        if transferred <= last_bytes or (transferred < size and now - last_update < 0.2):
            return
        last_update, last_bytes = now, transferred
        elapsed = max(now - started, 0.000001)
        progress(phase, transferred, size, transferred * 8 / elapsed / 1_000_000)

    return update
