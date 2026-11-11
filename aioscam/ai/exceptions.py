"""AI errors expose diagnostics without provider bodies, prompts or credentials."""

from typing import Optional


class AIError(Exception):
    """Base AI integration error."""


class AIRequestError(AIError):
    """
    The provider call failed.

    ``code`` (the provider's short error code) and ``request_id`` are set
    when the provider returned them; the response body is never kept, since
    it can quote the user's prompt.
    """

    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code: Optional[str] = None
        self.request_id: Optional[str] = None


class AIAuthenticationError(AIRequestError):
    """Provider rejected the credentials or access rights."""


class AIRateLimitError(AIRequestError):
    """Provider quota or request rate was exceeded."""


class AITimeoutError(AIRequestError):
    """The request deadline expired."""


class AIResponseError(AIError):
    """The provider did not return a usable text answer."""


class AIBusyError(AIError):
    """All bounded conversation slots are currently busy."""


class AIQuotaError(AIError):
    """
    The caller exceeded a usage limit configured on this bot (not the provider's).

    Attributes:
        retry_after: Seconds until the next request would be allowed.
    """

    def __init__(self, message: str, *, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = retry_after
