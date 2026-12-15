"""ISO 4217 currency codes for the prices the buyer sends and compares."""

import re
from typing import Any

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


def usd_named_limits_error(kpis: Any, currency: str) -> str | None:
    """Why ``kpis`` can't be used with a ``currency`` brief, or None.

    ``kpis.max_cpm_usd`` / ``kpis.target_cpm_usd`` are dollar amounts, so
    they only apply to a USD brief.
    """
    if not isinstance(kpis, dict) or currency == DEFAULT_CURRENCY:
        return None
    keys = sorted(k for k in ("max_cpm_usd", "target_cpm_usd") if k in kpis)
    if not keys:
        return None
    return (
        f"kpis.{', kpis.'.join(keys)} are USD amounts but the brief is in "
        f"{currency}; use kpis.max_cpm / kpis.target_cpm instead"
    )
