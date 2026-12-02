"""One Pi-wide reservation for explicit voice turns and optional presence speech."""

from __future__ import annotations

import os
import time
from contextlib import ExitStack, contextmanager

from common.runtime_lock import exclusive

from .ownership import lock_path

RECENT_VOICE_SECONDS = 2.5


@contextmanager
def audio_interaction(*, user_turn: bool):
    """Hold the turn through playback. Remember when explicit voice last ended."""
    path = lock_path().with_name(lock_path().name + ".interaction")
    with ExitStack() as owner:
        try:
            fd = owner.enter_context(exclusive(path, timeout_s=0))
        except OSError:
            # Busy or unavailable: leave the speaker unclaimed and keep listening.
            yield False
            return
        if not user_turn:
            raw = os.pread(fd, 64, 0)
            age = time.monotonic() - float(raw) if raw else float("inf")
            if 0 <= age < RECENT_VOICE_SECONDS:
                yield False
                return
        try:
            yield True
        finally:
            if user_turn:
                data = str(time.monotonic()).encode("ascii")
                if os.pwrite(fd, data, 0) != len(data):
                    raise OSError("incomplete voice turn record")
                os.ftruncate(fd, len(data))
