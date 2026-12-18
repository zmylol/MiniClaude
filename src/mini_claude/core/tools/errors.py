from __future__ import annotations


class RetryableToolError(Exception):
    """A transient failure the tool has confirmed is safe to replay."""

    error_type = "transient_error"


class RateLimitedError(RetryableToolError):
    """The upstream service rejected the request before execution."""

    error_type = "rate_limited"
