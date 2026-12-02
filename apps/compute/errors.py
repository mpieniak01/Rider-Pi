"""Stable transport/domain diagnostic codes without URLs or credentials."""

from __future__ import annotations


class ComputeError(RuntimeError):
    def __init__(self, code: str, status: int = 0, *, job_error: str | None = None) -> None:
        self.code = code
        self.status = status
        self.job_error = job_error
        super().__init__(code)
