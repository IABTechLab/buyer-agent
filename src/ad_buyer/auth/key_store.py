# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""Persistent API key storage for seller endpoints.

Keys are stored per seller URL in a JSON file.  Values are
base64-encoded to avoid storing raw secrets as plaintext on disk.
This is *not* encryption — it is a basic obfuscation layer that
prevents accidental exposure in casual file reads.  For production
deployments, back the store with a secrets manager or encrypted
file system.

The file and its directory are created owner-only (``0600`` / ``0700``) and
existing files are tightened to ``0600`` on every write, so other local
users cannot read the keys.
"""

import base64
import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_DIR_MODE = 0o700

_DEFAULT_STORE_PATH = Path.home() / ".ad_buyer" / "seller_keys.json"


class ApiKeyStore:
    """File-backed API key storage keyed by seller URL.

    Keys are base64-encoded on disk so that raw secret values do not
    appear in plaintext in the JSON file.

    Args:
        store_path: Path to the JSON file used for persistence.
            Defaults to ``~/.ad_buyer/seller_keys.json``.
    """

    def __init__(self, store_path: Path | None = None) -> None:
        self._path = store_path or _DEFAULT_STORE_PATH
        self._keys: dict[str, str] = {}
        self._load()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add_key(self, seller_url: str, api_key: str) -> None:
        """Store (or replace) an API key for *seller_url*."""
        url = self._normalize_url(seller_url)
        self._keys[url] = api_key
        self._save()

    def get_key(self, seller_url: str) -> str | None:
        """Return the API key for *seller_url*, or ``None``."""
        url = self._normalize_url(seller_url)
        return self._keys.get(url)

    def remove_key(self, seller_url: str) -> bool:
        """Remove the key for *seller_url*.  Returns ``True`` if it existed."""
        url = self._normalize_url(seller_url)
        if url in self._keys:
            del self._keys[url]
            self._save()
            return True
        return False

    def rotate_key(self, seller_url: str, new_key: str) -> None:
        """Replace the key for *seller_url* (or add if new)."""
        self.add_key(seller_url, new_key)

    def list_sellers(self) -> list[str]:
        """Return all seller URLs that have a stored key."""
        return list(self._keys.keys())

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _load(self) -> None:
        """Load keys from disk, decoding base64 values."""
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._keys = {
                url: base64.b64decode(encoded.encode()).decode() for url, encoded in raw.items()
            }
        except (json.JSONDecodeError, KeyError, UnicodeDecodeError, Exception) as exc:
            logger.warning("Could not load key store from %s: %s", self._path, exc)
            self._keys = {}

    def _save(self) -> None:
        """Persist keys to disk, encoding values as base64."""
        parent = self._path.parent
        created = not parent.exists()
        parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        if created:
            # mkdir's mode is masked by the umask; set it explicitly.
            parent.chmod(_DIR_MODE)
        encoded = {url: base64.b64encode(key.encode()).decode() for url, key in self._keys.items()}
        payload = json.dumps(encoded, indent=2, sort_keys=True)
        # Write a sibling temp file and rename it over the store, so a crash or
        # full disk mid-write leaves the previous keys intact. mkstemp creates
        # it owner-only; realpath keeps a symlinked store a symlink.
        target = Path(os.path.realpath(self._path))
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_url(url: str) -> str:
        """Strip trailing slashes for consistent key lookup."""
        return url.rstrip("/")
