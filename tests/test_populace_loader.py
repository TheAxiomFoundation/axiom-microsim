"""Unit tests for the pinned populace resolver, verifier, and reader.

These run without any real data file: the download is mocked, and the
HDFStore-layout reader is exercised against a tiny synthetic file built
in a tmp dir. The one integration behaviour that needs real bytes
(sha256 of the pinned artifact) is covered by hashing a stand-in file
whose digest we compute on the fly.
"""

from __future__ import annotations

import hashlib
import os
import warnings
from pathlib import Path

import h5py
import numpy as np
import pytest

from axiom_microsim.data import ecps_loader as el
from axiom_microsim.data import populace_loader as pl


# --- Pin constants are exported and well-formed ------------------------------


def test_pin_constants_exported() -> None:
    assert pl.POPULACE_US_REPO == "policyengine/populace-us"
    assert pl.POPULACE_US_FILENAME == "populace_us_2024.h5"
    assert pl.POPULACE_US_REVISION == ("populace-us-2024-f0af251-703bd81a565c-20260620T201958Z")
    # sha256 is 64 lowercase hex chars.
    assert len(pl.POPULACE_US_SHA256) == 64
    assert all(c in "0123456789abcdef" for c in pl.POPULACE_US_SHA256)


# --- sha256 verification -----------------------------------------------------


def _write_bytes(tmp_path: Path, data: bytes, name: str = "populace_us_2024.h5") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_sha256_of_file_matches_hashlib(tmp_path: Path) -> None:
    data = b"some population bytes" * 1000
    p = _write_bytes(tmp_path, data)
    assert pl.sha256_of_file(p) == hashlib.sha256(data).hexdigest()


def test_override_hash_mismatch_refuses_to_run(tmp_path: Path, monkeypatch) -> None:
    bad = _write_bytes(tmp_path, b"not the pinned artifact")
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(bad))
    with pytest.raises(pl.PopulaceVerificationError) as exc:
        pl.resolve_populace_path()
    msg = str(exc.value)
    assert "artifact hash mismatch" in msg
    assert "refusing to run on unverified population data" in msg


def test_resolve_populace_path_has_no_verify_bypass(tmp_path: Path, monkeypatch) -> None:
    bad = _write_bytes(tmp_path, b"not the pinned artifact")
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(bad))
    with pytest.raises(TypeError):
        pl.resolve_populace_path(verify=False)  # type: ignore[call-arg]


def test_override_matching_hash_passes(tmp_path: Path, monkeypatch) -> None:
    data = b"pretend this is the pinned artifact"
    good = _write_bytes(tmp_path, data)
    # Pin the module's expected hash to this file's digest for the test.
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", hashlib.sha256(data).hexdigest())
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(good))
    assert pl.resolve_populace_path() == good


def test_missing_override_file_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(tmp_path / "does-not-exist.h5"))
    with pytest.raises(FileNotFoundError):
        pl.resolve_populace_path()


# --- Pinned download path (mocked) uses the right HF arguments ---------------


def test_pinned_download_uses_dataset_repo_and_revision(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    data = b"downloaded pinned artifact"
    fake = _write_bytes(tmp_path, data)
    captured = {}

    def fake_download(*, repo_id, repo_type, filename, revision):
        captured.update(repo_id=repo_id, repo_type=repo_type, filename=filename, revision=revision)
        return str(fake)

    # huggingface_hub is a declared runtime dependency; skip defensively if
    # it is somehow absent so this assertion never masks an env problem.
    huggingface_hub = pytest.importorskip("huggingface_hub")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake_download)
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", hashlib.sha256(data).hexdigest())

    out = pl.resolve_populace_path()
    assert out == fake
    assert captured == {
        "repo_id": "policyengine/populace-us",
        "repo_type": "dataset",
        "filename": "populace_us_2024.h5",
        "revision": "populace-us-2024-f0af251-703bd81a565c-20260620T201958Z",
    }


# --- HDFStore-layout reader (raw input concepts only) ------------------------


def _make_populace_like(tmp_path: Path) -> Path:
    """Build a minimal populace-layout h5: entity/table compound datasets."""
    p = tmp_path / "mini_populace.h5"
    person = np.zeros(
        4,
        dtype=[
            ("index", "i8"),
            ("age", "f8"),
            ("person_household_id", "i8"),
            ("person_tax_unit_id", "i8"),
            ("employment_income_before_lsr", "f8"),
            ("pre_subsidy_rent", "f8"),
            ("unemployment_compensation", "f8"),
        ],
    )
    person["index"] = [0, 1, 2, 3]
    person["age"] = [40, 38, 10, 66]
    person["person_household_id"] = [1, 1, 1, 2]
    person["person_tax_unit_id"] = [1, 1, 1, 2]
    person["employment_income_before_lsr"] = [50000, 30000, 0, 0]
    person["pre_subsidy_rent"] = [12000, 0, 0, 9000]
    person["unemployment_compensation"] = [0, 2500, 0, 0]

    household = np.zeros(
        2,
        dtype=[
            ("index", "i8"),
            ("household_id", "i8"),
            ("state_fips", "i8"),
            ("household_weight", "f8"),
        ],
    )
    household["index"] = [0, 1]
    household["household_id"] = [1, 2]
    household["state_fips"] = [8, 8]  # both CO
    household["household_weight"] = [1000.0, 2000.0]

    with h5py.File(p, "w") as f:
        f.create_dataset("person/table", data=person)
        f.create_dataset("household/table", data=household)
    return p


def test_reader_reads_fields_by_entity(tmp_path: Path) -> None:
    p = _make_populace_like(tmp_path)
    with h5py.File(p, "r") as f:
        r = pl.PopulaceReader(f)
        np.testing.assert_array_equal(r.column("age"), [40, 38, 10, 66])
        np.testing.assert_array_equal(r.column("household_weight"), [1000.0, 2000.0])
        assert r.has("employment_income_before_lsr")
        assert not r.has("no_such_variable")


def test_reader_rejects_derived_names(tmp_path: Path) -> None:
    """Law-derived quantities are rule outputs, never population inputs."""
    p = _make_populace_like(tmp_path)
    with h5py.File(p, "r") as f:
        r = pl.PopulaceReader(f)
        # Raw input concepts resolve.
        np.testing.assert_array_equal(r.column("pre_subsidy_rent"), [12000, 0, 0, 9000])
        np.testing.assert_array_equal(r.column("unemployment_compensation"), [0, 2500, 0, 0])
        # Derived names fail loudly instead of being aliased.
        for derived in ("rent", "taxable_unemployment_compensation"):
            assert not r.has(derived)
            with pytest.raises(KeyError, match="compute it in rules"):
                r.column(derived)


def test_reader_unknown_variable_raises(tmp_path: Path) -> None:
    p = _make_populace_like(tmp_path)
    with h5py.File(p, "r") as f:
        r = pl.PopulaceReader(f)
        with pytest.raises(KeyError):
            r.column("totally_made_up_field")


# --- Loader end-to-end over the synthetic populace file ----------------------


def test_load_state_over_synthetic_populace(tmp_path: Path, monkeypatch) -> None:
    p = _make_populace_like(tmp_path)
    # Route the loader to this file via the pinned-copy override, and
    # pin the expected hash to it so verification passes.
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", pl.sha256_of_file(p))
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(p))
    monkeypatch.delenv("AXIOM_ECPS_PATH", raising=False)

    batch = el.load_state("CO", person_columns=("age", "pre_subsidy_rent"))
    assert batch.state == "CO"
    assert batch.n_households == 2
    assert batch.n_persons == 4
    # Raw gross-rent concept, kept per person.
    np.testing.assert_array_equal(batch.person_columns["pre_subsidy_rent"], [12000, 0, 0, 9000])
    np.testing.assert_array_equal(batch.household_weight, [1000.0, 2000.0])


# --- Source resolution order -------------------------------------------------


def test_explicit_path_sniffs_populace_layout(tmp_path: Path) -> None:
    p = _make_populace_like(tmp_path)
    with h5py.File(p, "r") as f:
        reader = el._reader_for(f)
    assert isinstance(reader, el._PopulaceColumnReader)


def test_explicit_path_sniffs_ecps_layout(tmp_path: Path) -> None:
    # Flat variable/year layout -> Enhanced CPS reader.
    ecps = tmp_path / "flat.h5"
    with h5py.File(ecps, "w") as f:
        f.create_dataset("age/2024", data=np.array([1.0, 2.0]))
    with h5py.File(ecps, "r") as f:
        reader = el._reader_for(f)
    assert isinstance(reader, el._EcpsColumnReader)


def test_ecps_env_var_emits_deprecation_warning(tmp_path: Path, monkeypatch) -> None:
    # A flat ECPS file present at AXIOM_ECPS_PATH should be used, with a
    # DeprecationWarning naming the migration.
    ecps = tmp_path / "flat.h5"
    with h5py.File(ecps, "w") as f:
        # Enough structure for _open_population to open + warn (reads happen
        # inside load_state; here we only assert the warning on open).
        f.create_dataset("household_id/2024", data=np.array([1, 2]))
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(ecps))
    monkeypatch.setenv("AXIOM_ECPS_SHA256", pl.sha256_of_file(ecps))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with el._open_population(None) as src:
            assert isinstance(src, el._EcpsColumnReader)
    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert deprecations, "expected a DeprecationWarning for the ECPS escape hatch"
    assert "populace" in str(deprecations[0].message)


def test_missing_ecps_env_file_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(tmp_path / "nope.h5"))
    with pytest.raises(FileNotFoundError):
        with el._open_population(None):
            pass


def test_explicit_missing_path_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        with el._open_population(tmp_path / "absent.h5"):
            pass


# --- Same-name swap and unpinned-legacy rejection ----------------------------


def _make_equal_length_swap(original: Path, replacement_values: list[float]) -> bytes:
    """Build a distinct valid HDF5 file with the exact same byte length as ``original``."""
    target_size = original.stat().st_size
    alt = original.parent / f"{original.stem}.alt.h5"
    with h5py.File(alt, "w") as f:
        f.create_dataset("household_id/2024", data=np.array(replacement_values, dtype=np.float64))
    raw = alt.read_bytes()
    alt.unlink()
    assert len(raw) <= target_size, f"alt ({len(raw)}) exceeded original ({target_size})"
    padded = raw + b"\x00" * (target_size - len(raw))
    assert len(padded) == target_size
    assert hashlib.sha256(padded).hexdigest() != pl.sha256_of_file(original)
    return padded


def test_ecps_env_var_without_sha256_refuses_to_open(tmp_path: Path, monkeypatch) -> None:
    ecps = tmp_path / "flat.h5"
    with h5py.File(ecps, "w") as f:
        f.create_dataset("household_id/2024", data=np.array([1.0, 2.0]))
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(ecps))
    monkeypatch.delenv("AXIOM_ECPS_SHA256", raising=False)

    with pytest.raises(pl.PopulaceVerificationError, match="AXIOM_ECPS_SHA256"):
        with el._open_population(None):
            pass


def test_rejects_same_name_swap_populace_override(tmp_path: Path, monkeypatch) -> None:
    p = _make_populace_like(tmp_path)
    pinned_sha = pl.sha256_of_file(p)
    orig_stat = p.stat()
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", pinned_sha)
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(p))
    monkeypatch.delenv("AXIOM_ECPS_PATH", raising=False)

    assert el.load_state("CO", person_columns=("age", "pre_subsidy_rent")).n_households == 2

    swapped = _make_equal_length_swap(p, [99.0, 100.0])
    p.write_bytes(swapped)
    os.utime(p, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        el.load_state("CO", person_columns=("age", "pre_subsidy_rent"))


def test_rejects_same_name_swap_explicit_path(tmp_path: Path, monkeypatch) -> None:
    p = _make_populace_like(tmp_path)
    pinned_sha = pl.sha256_of_file(p)
    orig_stat = p.stat()
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", pinned_sha)

    with el._open_population(p) as src:
        assert isinstance(src, el._PopulaceColumnReader)

    swapped = _make_equal_length_swap(p, [42.0, 43.0])
    p.write_bytes(swapped)
    os.utime(p, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        with el._open_population(p):
            pass


def test_rejects_same_name_swap_legacy_ecps(tmp_path: Path, monkeypatch) -> None:
    ecps = tmp_path / "flat.h5"
    with h5py.File(ecps, "w") as f:
        f.create_dataset("household_id/2024", data=np.array([1.0, 2.0], dtype=np.float64))
    pinned_sha = pl.sha256_of_file(ecps)
    orig_stat = ecps.stat()
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(ecps))
    monkeypatch.setenv("AXIOM_ECPS_SHA256", pinned_sha)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        with el._open_population(None) as src:
            assert isinstance(src, el._EcpsColumnReader)

    swapped = _make_equal_length_swap(ecps, [7.0, 8.0])
    ecps.write_bytes(swapped)
    os.utime(ecps, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        with el._open_population(None):
            pass


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        "   ",
        "deadbeef",
        "g" * 64,
        f"sha256:{'a' * 64}",
    ],
)
def test_verify_population_file_rejects_malformed_sha256(tmp_path: Path, bad_digest: str) -> None:
    sample = tmp_path / "sample.h5"
    sample.write_bytes(b"population payload")
    with pytest.raises(pl.PopulaceVerificationError, match="invalid expected sha256"):
        pl.verify_population_file(sample, expected_sha256=bad_digest)


def test_verify_population_file_normalizes_uppercase_and_whitespace(tmp_path: Path) -> None:
    sample = tmp_path / "sample.h5"
    sample.write_bytes(b"population payload")
    digest = pl.sha256_of_file(sample)
    resolved, actual = pl.verify_population_file(sample, expected_sha256=f"  {digest.upper()}\n")
    assert resolved == sample
    assert actual == digest


def test_public_load_state_enforces_expected_sha256_and_empty_args(
    tmp_path: Path, monkeypatch
) -> None:
    p = _make_populace_like(tmp_path)
    pinned_sha = pl.sha256_of_file(p)

    # Explicit path + matching expected_sha256 succeeds even when POPULACE_US_SHA256 differs.
    batch = el.load_state(
        "CO",
        path=p,
        person_columns=("age", "pre_subsidy_rent"),
        expected_sha256=pinned_sha,
    )
    assert batch.n_households == 2

    # Explicit path + mismatched expected_sha256 fails closed.
    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        el.load_state(
            "CO",
            path=p,
            person_columns=("age", "pre_subsidy_rent"),
            expected_sha256="0" * 64,
        )

    # Empty string path must not silently fall back to env/default.
    with pytest.raises(FileNotFoundError, match="empty"):
        el.load_state("CO", path="", person_columns=("age", "pre_subsidy_rent"))

    # Default / AXIOM_POPULACE_US_H5 branch also enforces caller-supplied expected_sha256.
    monkeypatch.delenv("AXIOM_ECPS_PATH", raising=False)
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(p))
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", pinned_sha)
    assert (
        el.load_state(
            "CO",
            person_columns=("age", "pre_subsidy_rent"),
            expected_sha256=pinned_sha,
        ).n_households
        == 2
    )
    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        el.load_state(
            "CO",
            person_columns=("age", "pre_subsidy_rent"),
            expected_sha256="f" * 64,
        )

    # Explicit expected_sha256="" on legacy branch must not fall back to AXIOM_ECPS_SHA256.
    ecps = tmp_path / "flat.h5"
    with h5py.File(ecps, "w") as f:
        f.create_dataset("household_id/2024", data=np.array([1.0, 2.0], dtype=np.float64))
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(ecps))
    monkeypatch.setenv("AXIOM_ECPS_SHA256", pl.sha256_of_file(ecps))
    with pytest.raises(pl.PopulaceVerificationError, match="invalid expected sha256"):
        with el._open_population(None, expected_sha256=""):
            pass


def test_population_identity_verifies_on_disk_and_normalizes(tmp_path: Path, monkeypatch) -> None:
    import huggingface_hub

    from axiom_microsim.data.population_identity import population_identity

    sample = tmp_path / "pop.h5"
    sample.write_bytes(b"original-bytes-01")
    digest = pl.sha256_of_file(sample)
    orig_stat = sample.stat()

    # Legacy override without AXIOM_ECPS_SHA256 fails closed.
    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setenv("AXIOM_ECPS_PATH", str(sample))
    monkeypatch.delenv("AXIOM_ECPS_SHA256", raising=False)
    with pytest.raises(pl.PopulaceVerificationError, match="AXIOM_ECPS_SHA256"):
        population_identity()

    # Malformed AXIOM_ECPS_SHA256 fails closed.
    monkeypatch.setenv("AXIOM_ECPS_SHA256", "not-a-sha")
    with pytest.raises(pl.PopulaceVerificationError, match="invalid expected sha256"):
        population_identity()

    # Uppercase/padded AXIOM_ECPS_SHA256 normalizes to lowercase hex.
    monkeypatch.setenv("AXIOM_ECPS_SHA256", f"  {digest.upper()}  ")
    ident_upper = population_identity()
    monkeypatch.setenv("AXIOM_ECPS_SHA256", digest)
    ident_lower = population_identity()
    assert ident_upper == ident_lower
    assert ident_lower[1] == digest

    # Same-name swap on AXIOM_ECPS_PATH fails closed.
    sample.write_bytes(b"tampered-bytes-99")
    os.utime(sample, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        population_identity()

    # Restore original bytes and verify same-name swap on AXIOM_POPULACE_US_H5 and HF cache.
    sample.write_bytes(b"original-bytes-01")
    os.utime(sample, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    monkeypatch.delenv("AXIOM_ECPS_PATH", raising=False)
    monkeypatch.delenv("AXIOM_ECPS_SHA256", raising=False)
    monkeypatch.setattr(pl, "POPULACE_US_SHA256", digest)
    monkeypatch.setenv(pl.POPULACE_ENV_VAR, str(sample))
    assert population_identity()[1] == digest

    sample.write_bytes(b"tampered-bytes-99")
    os.utime(sample, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        population_identity()

    monkeypatch.delenv(pl.POPULACE_ENV_VAR, raising=False)
    monkeypatch.setattr(huggingface_hub, "try_to_load_from_cache", lambda *a, **kw: str(sample))
    with pytest.raises(pl.PopulaceVerificationError, match="artifact hash mismatch"):
        population_identity()
