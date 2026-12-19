"""Verified cache identities for the population source used by the Axiom loaders."""

from __future__ import annotations

import os
from pathlib import Path

from . import populace_loader


def file_identity(path: Path) -> tuple:
    """Track replacements without reading a population or compiled artifact."""
    path = path.expanduser().resolve()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (str(path), None, None)
    return (str(path), stat.st_size, stat.st_mtime_ns)


def _verified_file_identity(
    path: Path,
    *,
    expected_sha256: str | None,
    label: str,
) -> tuple[tuple, str]:
    """Hash and verify ``path`` on disk, pairing fstat and sha256 from one fd."""
    expanded, digest, st = populace_loader.verify_population_file_with_stat(
        path,
        expected_sha256=expected_sha256,
        label=label,
    )
    resolved = expanded.resolve()
    return (str(resolved), st.st_size, st.st_mtime_ns), digest


def population_identity() -> tuple:
    """Return a sha256-verified cache identity for the active population source.

    Every on-disk source (legacy override, populace override, or cached HF
    download) is hashed and checked against its pinned sha256 so same-name
    swaps and unpinned legacy overrides fail closed before any warm cache hit.
    """
    # Match ecps_loader._open_population: an explicit legacy override wins.
    legacy = os.environ.get("AXIOM_ECPS_PATH")
    if legacy:
        legacy_sha256 = os.environ.get("AXIOM_ECPS_SHA256")
        if not legacy_sha256 or not legacy_sha256.strip():
            raise populace_loader.PopulaceVerificationError(
                "AXIOM_ECPS_PATH is set without AXIOM_ECPS_SHA256 — refusing to "
                "serve cached or live results on unverified legacy Enhanced CPS data."
            )
        return _verified_file_identity(
            Path(legacy),
            expected_sha256=legacy_sha256,
            label="legacy AXIOM_ECPS_PATH",
        )
    override = os.environ.get("AXIOM_POPULACE_US_H5")
    if override:
        return _verified_file_identity(
            Path(override),
            expected_sha256=populace_loader.POPULACE_US_SHA256,
            label=populace_loader.POPULACE_ENV_VAR,
        )

    # Resolve the downloaded pin from the HF cache without triggering a network
    # download. When present locally, verify its bytes on disk so a swapped
    # cache file cannot hit a warm baseline cache; a missing local copy still
    # carries the immutable pin identity for callers with an in-memory batch.
    from huggingface_hub import try_to_load_from_cache

    pin = (
        populace_loader.POPULACE_US_REPO,
        populace_loader.POPULACE_US_FILENAME,
        populace_loader.POPULACE_US_REVISION,
        populace_loader.normalize_expected_sha256(populace_loader.POPULACE_US_SHA256),
    )
    local = try_to_load_from_cache(pin[0], pin[1], revision=pin[2], repo_type="dataset")
    if isinstance(local, str):
        verified_file, _ = _verified_file_identity(
            Path(local),
            expected_sha256=populace_loader.POPULACE_US_SHA256,
            label=f"{pin[0]}@{pin[2]}/{pin[1]}",
        )
        return (*pin, verified_file)
    return (*pin, None)
