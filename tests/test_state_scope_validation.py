"""The ``state`` scope is an allowlist, not free-form text.

``state`` is forwarded to the PE subprocess as ``--state`` and
``scripts/compute_pe_one.py`` interpolates it into a cache filename it then
``pickle.load``s. A scope carrying ``/`` or ``..`` would escape the cache
directory and let the caller choose which pickle the server deserialises,
on an endpoint that is public and CORS ``*``. These tests pin both the API
boundary and the script's own defence.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings, strategies as st
from pydantic import ValidationError

from axiom_microsim import server
from axiom_microsim.data import ecps_loader


ROOT = Path(__file__).resolve().parents[1]
PE_SCRIPT = ROOT / "scripts" / "compute_pe_one.py"

# Path traversal, absolute paths, NUL/newline injection, and plain
# nonsense — none of these are a state.
REJECTED_SCOPES = [
    "x/../../../tmp/evil",
    "../../../etc/passwd",
    "US/../../evil",
    "..",
    "/etc/passwd",
    "CO/",
    "C:\\evil",
    "US\x00",
    "US\nCO",
    "ZZ",
    "",
    "C",
    "COO",
    "co-snap",
    "*",
]

PE_PAYLOAD = {
    "pe_total": 1.0,
    "pe_n_units": 1,
    "pe_weighted_filers": 1.0,
    "pe_weighted_total": 1.0,
    "pe_avg_per_filer": 1.0,
}


@pytest.fixture
def pe_python(monkeypatch, tmp_path):
    python_path = tmp_path / "python"
    python_path.write_text("")
    monkeypatch.setattr(server, "_PE_PYTHON", python_path)
    return python_path


@pytest.fixture
def forbid_subprocess(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("PE subprocess ran for a rejected state scope")

    monkeypatch.setattr(server._subprocess, "run", fail)


@pytest.fixture
def forbid_population_loaders(monkeypatch):
    def fail(state):
        raise AssertionError("loader reached for a rejected state scope")

    monkeypatch.setattr(server, "load_state", fail)
    monkeypatch.setattr(server, "load_state_tax_units", fail)
    # /ecps-stats imports these inside the handler; /microsim uses the
    # server's module-level aliases above. Guard both call sites.
    monkeypatch.setattr(ecps_loader, "load_state", fail)
    monkeypatch.setattr(ecps_loader, "load_state_tax_units", fail)


# --- API boundary -----------------------------------------------------------


@pytest.mark.parametrize("scope", REJECTED_SCOPES)
def test_compare_rejects_scope_with_422(scope, pe_python, forbid_subprocess):
    response = TestClient(server.app).post(
        "/compare", json={"program": "federal-income-tax", "state": scope, "year": 2026}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("program", ["co-snap", "federal-income-tax", "federal-ctc"])
@pytest.mark.parametrize("scope", REJECTED_SCOPES)
def test_microsim_rejects_scope_with_422(scope, program, forbid_population_loaders):
    response = TestClient(server.app).post(
        "/microsim", json={"program": program, "state": scope, "year": 2026}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("program", ["co-snap", "federal-income-tax", "federal-ctc"])
@pytest.mark.parametrize("scope", ["x/../../../tmp/evil", "ZZ", ""])
def test_ecps_stats_rejects_scope_with_422(scope, program, forbid_population_loaders):
    response = TestClient(server.app).get(
        "/ecps-stats", params={"program": program, "state": scope}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("program", ["co-snap", "federal-income-tax", "federal-ctc"])
def test_ecps_stats_loader_guards_cover_route_imports(
    program, forbid_population_loaders, monkeypatch
):
    """Bypass request validation to prove the spies catch loading first."""

    def forbid_population_access(*args, **kwargs):
        raise AssertionError("unguarded loader attempted population access")

    # A missing loader spy must fail this proof without fetching real data.
    # Its distinct message cannot satisfy the loader-spy assertion below.
    monkeypatch.setattr(ecps_loader, "_open_population", forbid_population_access)
    with pytest.raises(AssertionError, match="loader reached for a rejected state scope"):
        server.ecps_stats(program=program, state="ZZ")


@settings(
    max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    scope=st.text(max_size=80).filter(
        lambda scope: scope.strip().upper() not in server.VALID_STATE_SCOPES
    ),
    program=st.sampled_from(["co-snap", "federal-income-tax", "federal-ctc"]),
)
def test_invalid_scopes_never_reach_population_loaders(scope, program, forbid_population_loaders):
    client = TestClient(server.app)
    response = client.post("/microsim", json={"program": program, "state": scope, "year": 2026})
    assert response.status_code == 422
    response = client.get("/ecps-stats", params={"program": program, "state": scope})
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("sent", "normalised"),
    [("US", "US"), ("us", "US"), ("CO", "CO"), ("co", "CO"), (" ca ", "CA"), ("DC", "DC")],
)
def test_compare_accepts_and_normalises_valid_scopes(sent, normalised, monkeypatch, pe_python):
    seen: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        seen.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=json.dumps(PE_PAYLOAD), stderr="")

    monkeypatch.setattr(server._subprocess, "run", fake_run)

    response = TestClient(server.app).post(
        "/compare", json={"program": "federal-income-tax", "state": sent, "year": 2026}
    )

    assert response.status_code == 200
    assert response.json()["state"] == normalised
    argv = seen[0]
    assert argv[argv.index("--state") + 1] == normalised


def test_allowlist_is_the_50_states_plus_dc_plus_nationwide():
    assert len(server.VALID_STATE_SCOPES) == 52
    assert {"US", "CA", "CO", "DC", "WY"} <= server.VALID_STATE_SCOPES
    assert "PR" not in server.VALID_STATE_SCOPES


def test_validator_message_names_the_offending_value():
    with pytest.raises(ValueError, match="unknown state scope"):
        server._validate_state_scope("x/../../../tmp/evil")


@pytest.mark.parametrize("route", ["/microsim", "/compare"])
@pytest.mark.parametrize("scope", ["US", "CA", "DC"])
def test_co_snap_refuses_non_colorado_scope_before_work(route, scope, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("work started for a non-Colorado co-snap request")

    monkeypatch.setattr(server, "_run_co_snap", forbidden)
    monkeypatch.setattr(server._subprocess, "run", forbidden)
    response = TestClient(server.app).post(
        route, json={"program": "co-snap", "state": scope, "year": 2026}
    )
    assert response.status_code == 422
    assert "state must be CO for co-snap" in response.text


@pytest.mark.parametrize("model", [server.MicrosimRequest, server.CompareRequest])
@given(scope=st.sampled_from(sorted(server.VALID_STATE_SCOPES)))
def test_invariant_co_snap_accepts_only_colorado(model, scope):
    if scope == "CO":
        assert model(program="co-snap", state=scope).state == "CO"
    else:
        with pytest.raises(ValidationError, match="state must be CO"):
            model(program="co-snap", state=scope)


@pytest.mark.parametrize("model", [server.MicrosimRequest, server.CompareRequest])
@given(
    program=st.sampled_from(["federal-ctc", "federal-income-tax"]),
    scope=st.sampled_from(sorted(server.VALID_STATE_SCOPES)),
)
def test_invariant_federal_programs_accept_every_state_scope(model, program, scope):
    assert model(program=program, state=f" {scope.lower()} ").state == scope


@pytest.mark.parametrize("model", [server.MicrosimRequest, server.CompareRequest])
def test_co_snap_accepts_normalised_colorado(model):
    assert model(program="co-snap", state=" co ").state == "CO"


# --- compute_pe_one.py standalone defence -----------------------------------


def _load_pe_script():
    spec = importlib.util.spec_from_file_location("compute_pe_one", PE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The script cannot import the server's `STATE_FIPS` allowlist — it runs in
# PolicyEngine's own venv — so its check is a path-*shape* guard
# (`US` or two uppercase letters). That is enough to keep the value inside
# the cache directory; the semantic allowlist (is `ZZ` a real state?) is the
# API's job, which is why `ZZ` is absent below but rejected above.
SHAPE_REJECTED_SCOPES = [s for s in REJECTED_SCOPES if s != "ZZ"]


@pytest.mark.parametrize("scope", SHAPE_REJECTED_SCOPES)
def test_compute_pe_one_cache_path_rejects_scope(scope, monkeypatch, tmp_path):
    pe = _load_pe_script()
    monkeypatch.setattr(pe, "_CACHE_DIR", tmp_path)

    with pytest.raises(ValueError, match="invalid state scope"):
        pe._cache_path("federal-income-tax", scope, 2026)


# The subset of the corpus that genuinely walks out of the cache directory
# once interpolated into the filename. Pinned separately so the corpus can't
# quietly decay into a list of merely-malformed strings that prove nothing.
ESCAPING_SCOPES = [
    "x/../../../tmp/evil",
    "../../../etc/passwd",
    "US/../../evil",
]


@pytest.mark.parametrize("scope", ESCAPING_SCOPES)
def test_escaping_scopes_would_leave_the_cache_dir_unguarded(scope, tmp_path):
    """The vulnerability, stated directly: without the guard, where does it write?"""
    cache_dir = tmp_path / "cache"

    unguarded = (cache_dir / f"federal-income-tax-{scope}-2026.pkl").resolve()

    assert not unguarded.is_relative_to(cache_dir.resolve())


def test_compute_pe_one_rejects_scope_before_touching_the_filesystem(monkeypatch, tmp_path):
    pe = _load_pe_script()
    monkeypatch.setattr(pe, "_CACHE_DIR", tmp_path / "cache")

    def boom(*args, **kwargs):
        raise AssertionError("built a sim for a rejected state scope")

    monkeypatch.setattr(pe, "_build_sim", boom)
    monkeypatch.setattr(pe, "_run_program", boom)

    with pytest.raises(ValueError, match="invalid state scope"):
        pe._baseline_run_cached("federal-income-tax", "x/../../../tmp/evil", 2026)

    assert not (tmp_path / "cache").exists()


def test_compute_pe_one_rejects_unknown_program(monkeypatch, tmp_path):
    pe = _load_pe_script()
    monkeypatch.setattr(pe, "_CACHE_DIR", tmp_path)

    with pytest.raises(ValueError, match="unknown program"):
        pe._cache_path("../../evil", "US", 2026)


@pytest.mark.parametrize("scope", ["US", "CO", "DC"])
def test_compute_pe_one_cache_path_stays_inside_the_cache_dir(scope, monkeypatch, tmp_path):
    import hashlib

    from axiom_microsim.data import populace_loader

    population = tmp_path / "population.h5"
    population.write_bytes(b"population fixture")
    monkeypatch.delenv("AXIOM_PE_ECPS_PATH", raising=False)
    monkeypatch.delenv("AXIOM_PE_ECPS_SHA256", raising=False)
    monkeypatch.delenv("AXIOM_ECPS_PATH", raising=False)
    monkeypatch.delenv("AXIOM_ECPS_SHA256", raising=False)
    monkeypatch.setenv("AXIOM_POPULACE_US_H5", str(population))
    monkeypatch.setattr(
        populace_loader,
        "POPULACE_US_SHA256",
        hashlib.sha256(population.read_bytes()).hexdigest(),
    )
    monkeypatch.setattr("importlib.metadata.version", lambda name: "test-policyengine-us")
    pe = _load_pe_script()
    monkeypatch.setattr(pe, "_CACHE_DIR", tmp_path)

    path = pe._cache_path("federal-income-tax", scope, 2026)

    assert path.parent == tmp_path
    assert re.fullmatch(rf"federal-income-tax-{scope}-2026-[0-9a-f]{{64}}\.pkl", path.name)


def test_compute_pe_one_year_cannot_inject_a_path(monkeypatch, tmp_path):
    """``year`` reaches the same filename; it is coerced to an int, not formatted raw."""
    pe = _load_pe_script()
    monkeypatch.setattr(pe, "_CACHE_DIR", tmp_path)

    with pytest.raises(ValueError):
        pe._cache_path("federal-income-tax", "US", "../../evil")
