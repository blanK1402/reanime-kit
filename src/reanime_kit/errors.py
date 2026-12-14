"""What can go wrong, as codes. The program that uses the package decides the text."""

from typing import Any


class ReanimeError(Exception):
    """A call to reanime failed. ``code`` says why, ``params`` fills in the details."""

    def __init__(self, code: str, **params: Any) -> None:
        self.code = code
        self.params = params
        super().__init__(f"{code}: {params}" if params else code)


class ReanimeUnavailable(ReanimeError):
    """reanime, or what the package needs to reach it, is not there: not the caller's fault."""
