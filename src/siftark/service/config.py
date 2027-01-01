"""Service-layer library configuration and derived directory layout.

``default_config()`` resolution priority:
explicit ``root`` > ``SIFTARK_LIBRARY_ROOT`` > ``CLIP_LIBRARY_ROOT`` (legacy)
> ``~/Library/Application Support/Siftark/config.json`` > ``~/Documents/Siftark Library``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from siftark.service.user_config import (
    CLIP_LIBRARY_ROOT_ENV,
    DEFAULT_LIBRARY_ROOT,
    SIFTARK_LIBRARY_ROOT_ENV,
    load_user_config,
)

__all__ = [
    "CLIP_LIBRARY_ROOT_ENV",
    "DEFAULT_LIBRARY_ROOT",
    "LibraryConfig",
    "SIFTARK_LIBRARY_ROOT_ENV",
    "default_config",
]


@dataclass(frozen=True)
class LibraryConfig:
    """Library root and derived paths (read-only)."""

    library_root: Path

    @property
    def policy_path(self) -> Path:
        """policy/policy.json (policy gate)."""
        return self.library_root / "policy" / "policy.json"

    @property
    def catalog_path(self) -> Path:
        """catalog.sqlite (metadata catalog)."""
        return self.library_root / "catalog.sqlite"

    @property
    def objects_root(self) -> Path:
        """objects/ (authoritative capture bundles)."""
        return self.library_root / "objects"

    @property
    def cache_media_root(self) -> Path:
        """cache/media/ (temporary media, cleaned per retention policy)."""
        return self.library_root / "cache" / "media"

    @property
    def jobs_root(self) -> Path:
        """jobs/ (redacted job logs)."""
        return self.library_root / "jobs"

    @property
    def exports_root(self) -> Path:
        """exports/ (exported bundles / reports)."""
        return self.library_root / "exports"


def default_config(root: str | Path | None = None) -> LibraryConfig:
    """Resolve library root: explicit root > env > config.json > neutral default."""
    if root is not None:
        return LibraryConfig(library_root=Path(root).expanduser())
    return LibraryConfig(library_root=load_user_config().library_root)
