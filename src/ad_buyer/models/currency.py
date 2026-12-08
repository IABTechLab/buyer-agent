"""ISO 4217 currency codes for the prices the buyer sends and compares."""

import re

DEFAULT_CURRENCY = "USD"

_CODE = re.compile(r"^[A-Z]{3}$")


def normalize_currency_code(code: str) -> str:
    """``code`` as an upper-case ISO 4217 alphabetic code.

    Raises:
        ValueError: ``code`` is not three letters.
    """
    normalized = code.strip().upper() if isinstance(code, str) else ""
    if not _CODE.match(normalized):
        raise ValueError(f"currency must be a 3-letter ISO 4217 code, got {code!r}")
    return normalized
