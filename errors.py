"""Shared exception types."""

from __future__ import annotations


class ApiError(Exception):
    """HTTP-facing validation/business error with a user-readable message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message
