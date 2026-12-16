"""Run CO SNAP over an :class:`EcpsBatch` via the engine binary.

We were going to use the dense (columnar) entry point. CO SNAP's where-
clauses reference derived values, which the dense compiler does not yet
support. So this v1 batches every CO household into a single
``CompiledExecutionRequest`` and shells out to the engine binary once.

For 413 CO households this lands in well under 5 s on a laptop. When the
dense compiler grows derived-where support, we swap the inner call for a
``CompiledDenseProgram.execute`` and the rest of the pipeline (project +
aggregate) stays unchanged.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal

import numpy as np
import orjson
from ruamel.yaml import YAML

from ..data.ecps_loader import EcpsBatch, TaxUnitBatch
from ..data.population_identity import file_identity, population_identity
from ..project.co_snap import CoSnapProjection, project as project_co_snap
from ..project.federal_ctc import FedCtcProjection, project as project_federal_ctc
from ..project.federal_income_tax import (
    FedIncomeTaxProjection,
    project as project_federal_income_tax,
)
from .relation_layout import RelationLayout, relation_layout_for_artifact

# --- Bounded LRU for request-bytes caches -----------------------------------
#
# Each cache entry is the encoded engine input — up to ~141 MB for CTC US,
# ~41 MB for CO SNAP CO. Without a cap, hitting every state for every
# program would pile ~7 GB of cached bytes into the Modal container's
# 8 GB. Bound at REQUEST_CACHE_MAX_ENTRIES (worst case ~1.1 GB).

REQUEST_CACHE_MAX_ENTRIES = 8


class _BoundedRequestCache:
    """Thread-safe LRU keyed by tuple → bytes. Move-to-end on get and put."""

    def __init__(self, max_entries: int = REQUEST_CACHE_MAX_ENTRIES) -> None:
        self._max = max_entries
        self._d: OrderedDict[tuple, bytes] = OrderedDict()
        self._lock = Lock()

    def get(self, key: tuple) -> bytes | None:
        with self._lock:
            v = self._d.get(key)
            if v is not None:
                self._d.move_to_end(key)
            return v

    def __contains__(self, key: tuple) -> bool:
        with self._lock:
            return key in self._d

    def __getitem__(self, key: tuple) -> bytes:
        with self._lock:
            v = self._d[key]
            self._d.move_to_end(key)
            return v

    def __setitem__(self, key: tuple, value: bytes) -> None:
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
            self._d[key] = value
            while len(self._d) > self._max:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._d)


# --- Locations ---------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS_DIR = Path(os.environ.get("AXIOM_ARTIFACTS_DIR", str(ROOT / "engine" / "artifacts")))
RULES_US_DIR = Path(os.environ.get("AXIOM_RULES_US_DIR", str(ROOT / "engine" / "rules-us")))
RULES_US_CO_DIR = Path(
    os.environ.get("AXIOM_RULES_US_CO_DIR", str(ROOT / "engine" / "rules-us-co"))
)
ENGINE_BIN = Path(
    os.environ.get(
        "AXIOM_RULES_ENGINE_BINARY",
        str(ROOT / "engine" / "axiom-rules-engine" / "target" / "release" / "axiom-rules-engine"),
    )
)

CO_SNAP_PROGRAM_REL = "policies/cdhs/snap/fy-2026-benefit-calculation.yaml"
CO_SNAP_BASELINE_PROGRAM = RULES_US_CO_DIR / CO_SNAP_PROGRAM_REL
CO_SNAP_BASELINE_ARTIFACT = ARTIFACTS_DIR / "co-snap.compiled.json"
# Schema dump (input slots × dtypes × defaults) generated from the artifact
# by axiom-co-snap. We need the full slot list because the engine demands
# every input filled — there's no implicit "use the compiled default."
CO_SNAP_BASE_SCHEMA = ARTIFACTS_DIR / "co-snap-base.json"

# §1(j) federal income tax — top-level program YAML. Compiles the §1(j)
# brackets logic together with §1(h) capital-gains imports and the
# rev-proc bracket parameters. Has no synthetic-program slug — we use
# the natural module IDs.
FED_INCOME_TAX_PROGRAM_REL = "statutes/26/1/j.yaml"

# §24(h) Child Tax Credit — TaxUnit-rooted, year period.
FED_CTC_PROGRAM_REL = "statutes/26/24/h.yaml"
FED_CTC_RELATION_NAME = "us:statutes/26/24/h#relation.dependent_of_tax_unit"

FED_CTC_OUTPUT_IDS: dict[str, str] = {
    "ctc_maximum_before_phase_out_under_subsection_h": "us:statutes/26/24/h#ctc_maximum_before_phase_out_under_subsection_h",
    "ctc_qualifying_children_under_subsection_h": "us:statutes/26/24/h#ctc_qualifying_children_under_subsection_h",
    "ctc_other_dependents_under_subsection_h": "us:statutes/26/24/h#ctc_other_dependents_under_subsection_h",
    "ctc_phase_out_threshold_under_subsection_h": "us:statutes/26/24/h#ctc_phase_out_threshold_under_subsection_h",
    "ctc_refundable_maximum_under_subsection_h": "us:statutes/26/24/h#ctc_refundable_maximum_under_subsection_h",
}
FED_CTC_DEFAULT_OUTPUTS: tuple[str, ...] = tuple(FED_CTC_OUTPUT_IDS)

CO_SNAP_RELATION_NAME = "us:statutes/7/2012/j#relation.member_of_household"

# Entity kinds on dataset input records. The engine derives each entity id's
# kind from these labels and, under strict binding (axiom-rules-engine#190),
# rejects a relation tuple that puts an id in a slot expecting another kind.
# Tuple order comes from the artifact; see relation_layout.py.
TAX_UNIT = "TaxUnit"
PERSON = "Person"
HOUSEHOLD = "Household"

# CO SNAP's compiled artifact carries schema name "co-snap.fy-2026" and
# expects InputRecord.name in the synthetic-input form. Mirrors
# `SYNTHETIC_INPUT_PREFIX` in axiom-co-snap/src/lib/programs/co-snap.ts.
CO_SNAP_INPUT_PREFIX = "axiom:co-snap-fy-2026#input."


def _input_id(slot: str) -> str:
    return CO_SNAP_INPUT_PREFIX + slot


# §1(j) outputs — TaxUnit-rooted, period=Year. The engine echoes the
# absolute id back as the dict key; we reverse-map to a friendly name.
FED_INCOME_TAX_OUTPUT_IDS: dict[str, str] = {
    "income_tax_main_rates": "us:statutes/26/1/j#income_tax_main_rates",
    "regular_tax_before_credits": "us:statutes/26/1/j#regular_tax_before_credits",
    "ordinary_taxable_income": "us:statutes/26/1/j#ordinary_taxable_income",
}
FED_INCOME_TAX_DEFAULT_OUTPUTS: tuple[str, ...] = tuple(FED_INCOME_TAX_OUTPUT_IDS)


# --- Reform overrides --------------------------------------------------------


@dataclass(frozen=True)
class ParameterOverride:
    """A single parameter patch.

    Mirrors the ``ParameterOverride`` shape in
    ``axiom-co-snap/src/lib/engine/patch-params.ts`` so a reform expressed
    in either app evaluates to the same patched program.
    """

    repo: Literal["rules-us", "rules-us-co"]
    file_relative: str
    parameter: str
    patch_kind: Literal["scale_values", "set_values", "scale_formula", "set_formula"]
    multiplier: float | None = None
    values: dict[int, float] | None = None
    formula: str | None = None


# --- Result ------------------------------------------------------------------


@dataclass
class MicrosimResult:
    program: str
    state: str
    period_year: int
    n_households: int
    n_persons: int
    household_weight: np.ndarray
    outputs: dict[str, np.ndarray]


# --- Public entry point ------------------------------------------------------

# Outputs we care about, by friendly name → absolute legal ID. The engine
# accepts either the absolute id in the request and returns it back; the
# friendly-name layer here keeps callers (CLI, server, aggregators) from
# having to know about RuleSpec coordinates.
DEFAULT_OUTPUT_IDS: dict[str, str] = {
    "snap_allotment": "us-co:regulations/10-ccr-2506-1/4.207.2#snap_allotment",
    "snap_regular_month_allotment": "us:statutes/7/2017/a#snap_regular_month_allotment",
    "snap_maximum_allotment": "us:policies/usda/snap/fy-2026-cola/maximum-allotments#snap_maximum_allotment",
    "snap_net_income_for_allotment": "us:statutes/7/2017/a#snap_net_income_for_allotment",
}
DEFAULT_OUTPUTS: tuple[str, ...] = tuple(DEFAULT_OUTPUT_IDS)

CO_SNAP_EXCESS_SHELTER_OUTPUT = "us-co:regulations/10-ccr-2506-1/4.407.3#excess_shelter_deduction"
FED_SNAP_EXCESS_SHELTER_INPUT = "us:statutes/7/2014/e/6/A#input.snap_excess_shelter_deduction"


def _batch_digest(batch: EcpsBatch | TaxUnitBatch) -> str:
    """Hash a batch's contents, so a caller's own batch never reads another's cached bytes."""
    digest = sha256()

    def add(name: str, array: np.ndarray) -> None:
        digest.update(f"{name}:{array.dtype.str}:{array.shape}:".encode())
        digest.update(repr(array.tolist()).encode() if array.dtype.hasobject else array.tobytes())

    for name, value in sorted(vars(batch).items()):
        if isinstance(value, np.ndarray):
            add(name, value)
        elif isinstance(value, dict):
            for column in sorted(value):
                add(f"{name}.{column}", np.asarray(value[column]))
        else:
            digest.update(f"{name}={value!r};".encode())
    return digest.hexdigest()


def run_co_snap(
    batch: EcpsBatch,
    *,
    period_year: int = 2026,
    overrides: list[ParameterOverride] | None = None,
    outputs: tuple[str, ...] = DEFAULT_OUTPUTS,
) -> MicrosimResult:
    projection = project_co_snap(batch, period_year=period_year)
    artifact_path, scratch = _artifact_for(overrides)
    cache_key = (
        "co-snap",
        batch.state,
        period_year,
        outputs,
        population_identity(),
        _batch_digest(batch),
    )
    try:
        out = _execute_compiled(
            projection,
            artifact_path,
            period_year,
            outputs,
            cache_key=cache_key,
        )
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
            artifact_path.unlink(missing_ok=True)

    return MicrosimResult(
        program="co-snap",
        state=batch.state,
        period_year=period_year,
        n_households=batch.n_households,
        n_persons=batch.n_persons,
        household_weight=batch.household_weight,
        outputs=out,
    )


def run_federal_ctc(
    batch: TaxUnitBatch,
    *,
    period_year: int = 2026,
    overrides: list[ParameterOverride] | None = None,
    outputs: tuple[str, ...] = FED_CTC_DEFAULT_OUTPUTS,
) -> "MicrosimResult":
    """Execute the §24(h) CTC RuleSpec module over an ECPS tax-unit batch.

    All §24(h) computation lives in rules-us/statutes/26/24/h.yaml; this
    function only orchestrates: project → compile → run-compiled → decode.
    """
    projection = project_federal_ctc(batch, period_year=period_year)
    artifact_path, scratch = _ctc_artifact_for(overrides)
    cache_key = (
        "federal-ctc",
        batch.state,
        period_year,
        outputs,
        population_identity(),
        _batch_digest(batch),
    )
    try:
        out = _execute_ctc(
            projection,
            artifact_path,
            period_year,
            outputs,
            cache_key=cache_key,
        )
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
            artifact_path.unlink(missing_ok=True)

    return MicrosimResult(
        program="federal-ctc",
        state=batch.state,
        period_year=period_year,
        n_households=projection.n_tax_units,
        n_persons=batch.n_persons,
        household_weight=batch.tax_unit_weight,
        outputs=out,
    )


def run_federal_income_tax(
    batch: TaxUnitBatch,
    *,
    period_year: int = 2026,
    overrides: list[ParameterOverride] | None = None,
    outputs: tuple[str, ...] = FED_INCOME_TAX_DEFAULT_OUTPUTS,
) -> "MicrosimResult":
    """Run §1(j) federal income tax over an ECPS tax-unit batch.

    Uses the dense in-process engine path — `CompiledDenseProgram` reads
    numpy columns directly, no JSON, no subprocess. ~50× faster than
    the JSON `run-compiled` path for §1(j); see PERFORMANCE.md.
    """
    projection = project_federal_income_tax(batch, period_year=period_year)

    # Reform: patch YAML in a scratch tree, dense-compile from the
    # scratch program. Dense compile is ~5 ms. Baseline compiles from a
    # persistent staged tree so `us:` ids/imports resolve (see
    # _staged_rules_trees).
    if overrides:
        program_path, scratch = _patched_program_for_fed_income_tax(overrides)
        tree = _scratch_tree(scratch)
    else:
        tree = _baseline_rules_tree()
        program_path, scratch = tree.repo_dir("rules-us") / FED_INCOME_TAX_PROGRAM_REL, None

    try:
        out = _execute_fed_income_tax_dense(projection, program_path, period_year, outputs, tree)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)

    return MicrosimResult(
        program="federal-income-tax",
        state=batch.state,
        period_year=period_year,
        n_households=projection.n_tax_units,
        n_persons=batch.n_persons,
        household_weight=batch.tax_unit_weight,
        outputs=out,
    )


# --- Federal income tax (dense path) ----------------------------------------

FED_INCOME_TAX_BASELINE_PROGRAM = RULES_US_DIR / FED_INCOME_TAX_PROGRAM_REL


def _patched_program_for_fed_income_tax(
    overrides: list[ParameterOverride],
) -> tuple[Path, Path]:
    """Copy rules-us to a scratch tree, patch, return (program_yaml, scratch_root)."""
    scratch = _staged_rules_trees()
    with _cleaned_up_on_failure(scratch):
        dst = _scratch_tree(scratch).repo_dir("rules-us")
        for ov in overrides:
            if ov.repo != "rules-us":
                raise ValueError(
                    f"federal-income-tax overrides must target rules-us, got {ov.repo}"
                )
            _patch_yaml(_resolve_override_target(dst, ov.file_relative), ov)
    return dst / FED_INCOME_TAX_PROGRAM_REL, scratch


def _execute_fed_income_tax_dense(
    projection: FedIncomeTaxProjection,
    program_yaml: Path,
    period_year: int,
    output_names: tuple[str, ...],
    tree: _RulesTree,
) -> dict[str, np.ndarray]:
    """In-process dense execution. No JSON, no subprocess."""
    from axiom_rules_engine.dense import CompiledDenseProgram

    # Like the CLI's `compile`, the binding's `from_file` takes the RuleSpec
    # roots in current engines, and nothing of the kind in older ones.
    if "rulespec_roots" in inspect.signature(CompiledDenseProgram.from_file).parameters:
        program = CompiledDenseProgram.from_file(
            str(program_yaml.resolve()), rulespec_roots=[str(tree.root.resolve())], entity=TAX_UNIT
        )
    else:
        program = CompiledDenseProgram.from_file(str(program_yaml), entity=TAX_UNIT)
    # The projection keys inputs by their full RuleSpec id; the dense
    # binding wants bare slot names.
    dense_inputs = {
        full_id.split("#input.", 1)[1]: column for full_id, column in projection.inputs.items()
    }
    raw = program.execute(
        period_kind="year",
        start=f"{period_year}-01-01",
        end=f"{period_year}-12-31",
        inputs=dense_inputs,
        outputs=list(output_names),
    )
    out_block = raw.get("outputs", raw)
    arrays: dict[str, np.ndarray] = {}
    for name in output_names:
        v = out_block.get(name)
        if v is None:
            arrays[name] = np.zeros(projection.n_tax_units, dtype=np.float64)
        else:
            arrays[name] = np.asarray(v, dtype=np.float64)
    return arrays


# --- Schema (input slots + defaults) ----------------------------------------


@dataclass
class _SlotSpec:
    name: str
    dtype: str  # "bool" | "integer" | "decimal" | "date"
    default: object


def _load_schema() -> tuple[list[_SlotSpec], list[_SlotSpec]]:
    if not CO_SNAP_BASE_SCHEMA.exists():
        raise FileNotFoundError(
            f"CO SNAP schema dump missing at {CO_SNAP_BASE_SCHEMA}. Copy it from "
            f"axiom-co-snap/engine/artifacts/co-snap-base.json."
        )
    schema = orjson.loads(CO_SNAP_BASE_SCHEMA.read_bytes())
    hh = [_SlotSpec(s["name"], s["dtype"], s["default"]) for s in schema["household_inputs"]]
    pe = [_SlotSpec(s["name"], s["dtype"], s["default"]) for s in schema["person_inputs"]]
    return hh, pe


_HH_SLOTS: list[_SlotSpec] | None = None
_PERSON_SLOTS: list[_SlotSpec] | None = None


def _slots() -> tuple[list[_SlotSpec], list[_SlotSpec]]:
    global _HH_SLOTS, _PERSON_SLOTS
    if _HH_SLOTS is None or _PERSON_SLOTS is None:
        _HH_SLOTS, _PERSON_SLOTS = _load_schema()
    return _HH_SLOTS, _PERSON_SLOTS


# --- Rules layout and the engine's compile contract (#25) -------------------
#
# rulespec-us has two layouts. The flat one keeps one checkout per
# jurisdiction (``rulespec-us/statutes/...``, ``rulespec-us-co/policies/...``).
# The monorepo puts each jurisdiction in its own directory
# (``rulespec-us/us/statutes/...``, ``rulespec-us/us-co/policies/...``).
# Module ids are the same in both: ``us:statutes/26/24/h``.
#
# Engines differ in what they take and read:
#
# * Engines whose ``compile`` takes ``--rulespec-root`` require it, and read
#   only the monorepo layout.
# * Other engines take only ``--program`` and ``--output``. Some read both
#   layouts (the v0.1.1 and v0.1.2 releases); others, such as the SHA
#   modal_app.py pins, read only the flat one and name monorepo modules
#   ``us:us/statutes/...``.
#
# So the layout comes from the top level of AXIOM_RULES_US_DIR, the flag from
# what the engine answers to ``compile --help``, and the engine judges the
# layout itself. Public ``repo`` / ``file_relative`` values keep their
# flat-era meaning in both layouts.

RulesLayout = Literal["flat", "jurisdiction"]

# Public ``repo`` name → the monorepo directory its ``file_relative`` paths
# resolve under.
JURISDICTION_DIRS: dict[str, str] = {"rules-us": "us", "rules-us-co": "us-co"}
# The content roots a jurisdiction holds; at a checkout's top level they mean flat.
_FLAT_TOP_LEVEL_DIRS = ("legislation", "policies", "regulations", "statutes")


def _rules_layout(tree: Path) -> RulesLayout:
    """Tell a flat rules checkout from a jurisdiction-layout monorepo."""
    flat = any((tree / name).is_dir() for name in _FLAT_TOP_LEVEL_DIRS)
    jurisdiction = (tree / JURISDICTION_DIRS["rules-us"]).is_dir()
    if flat != jurisdiction:
        return "flat" if flat else "jurisdiction"
    raise ValueError(
        f"cannot tell the RuleSpec layout of {tree}: expected either top-level "
        f"{'/, '.join(_FLAT_TOP_LEVEL_DIRS)}/ (flat) or a us/ jurisdiction directory"
    )


@dataclass(frozen=True)
class _RulesTree:
    """Where one compile reads RuleSpec from."""

    layout: RulesLayout
    # Flat: the ``rulespec-us`` checkout. Jurisdiction: the monorepo root, which
    # is also the ``--rulespec-root`` a current engine gets.
    root: Path
    # Flat only: the ``rulespec-us-co`` checkout.
    co_root: Path | None = None

    def repo_dir(self, repo: str) -> Path:
        """The directory a public ``repo``'s ``file_relative`` paths resolve under."""
        if repo not in JURISDICTION_DIRS:
            raise ValueError(f"unknown rules repo {repo!r}")
        if self.layout == "jurisdiction":
            return self.root / JURISDICTION_DIRS[repo]
        if repo == "rules-us":
            return self.root
        if self.co_root is None:
            raise ValueError("this rules tree holds no rules-us-co checkout")
        return self.co_root


def _scratch_tree(scratch: Path) -> _RulesTree:
    """The tree :func:`_staged_rules_trees` laid out under ``scratch``."""
    root = scratch / "rulespec-us"
    layout = _rules_layout(root)
    return _RulesTree(layout, root, scratch / "rulespec-us-co" if layout == "flat" else None)


def _engine_takes_rulespec_root() -> bool:
    """Whether ``ENGINE_BIN``'s ``compile`` takes ``--rulespec-root``.

    Probed once per binary build: engines that take it print a usage naming it
    and exit 0, and the rootless engines reject ``--help`` as an unknown
    argument. An answer that names no ``--rulespec-root`` reads as rootless; if
    that is wrong, the engine's own compile error says a root is missing.
    """
    stat = ENGINE_BIN.stat()
    return _probe_rulespec_root_flag(str(ENGINE_BIN), stat.st_mtime_ns, stat.st_size)


@functools.cache
def _probe_rulespec_root_flag(binary: str, _mtime_ns: int, _size: int) -> bool:
    proc = subprocess.run([binary, "compile", "--help"], capture_output=True, timeout=60)
    return proc.returncode == 0 and b"--rulespec-root" in proc.stdout


# An engine that reads only the flat layout names a monorepo module after its
# jurisdiction directory too. A program with imports fails inside the engine
# first, on an import it can't resolve; an import-free one such as the CTC
# compiles, and its runs would fail later with a less useful error.
_JURISDICTION_IN_ID = tuple(f'"us:{d}/'.encode() for d in JURISDICTION_DIRS.values())


def _check_jurisdiction_ids(artifact: Path) -> None:
    data = artifact.read_bytes()
    if any(marker in data for marker in _JURISDICTION_IN_ID):
        # A baseline artifact is reused whenever its file exists, so a misnamed
        # one must not stay behind for the next run, or for the next engine.
        artifact.unlink(missing_ok=True)
        raise RuntimeError(
            f"axiom-rules-engine at {ENGINE_BIN} named the monorepo's modules after their "
            f"jurisdiction directory (us:us/...), so it reads only the flat layout. Use an "
            f"engine that reads the us/ layout, or flat rules-us and rules-us-co checkouts."
        )


def _stage_jurisdiction_trees(*, include_co: bool) -> Path:
    """:func:`_staged_rules_trees` for a monorepo checkout."""
    repos = ("rules-us", "rules-us-co") if include_co else ("rules-us",)
    for repo in repos:
        if not (RULES_US_DIR / JURISDICTION_DIRS[repo]).is_dir():
            raise FileNotFoundError(
                f"{JURISDICTION_DIRS[repo]}/ missing from the rulespec-us checkout "
                f"at {RULES_US_DIR}"
            )
    scratch = Path(tempfile.mkdtemp(prefix="axiom-microsim-rules-"))
    with _cleaned_up_on_failure(scratch):
        for repo in repos:
            directory = JURISDICTION_DIRS[repo]
            shutil.copytree(
                RULES_US_DIR / directory, scratch / "rulespec-us" / directory, symlinks=False
            )
    return scratch


def _compile_command(program_yaml: Path, output_json: Path, tree: _RulesTree) -> list[str]:
    """The engine's compile command for ``program_yaml``, which lies in ``tree``.

    An engine without ``--rulespec-root`` gets the same command as before #25.
    One with it also gets ``tree.root`` as the root, with both paths absolute
    and canonical, as it requires.
    """
    if _engine_takes_rulespec_root():
        cmd = [
            str(ENGINE_BIN),
            "compile",
            "--program",
            str(program_yaml.resolve()),
            "--rulespec-root",
            str(tree.root.resolve()),
        ]
    else:
        cmd = [str(ENGINE_BIN), "compile", "--program", str(program_yaml)]
    return [*cmd, "--output", str(output_json)]


def _compile_program(program_yaml: Path, output_json: Path, tree: _RulesTree) -> None:
    """Compile ``program_yaml`` into ``output_json``; the builders call this.

    A refusal raises ``RuntimeError`` with the engine's own message, and so does
    an engine that misnames the monorepo's modules (:func:`_check_jurisdiction_ids`).
    """
    try:
        _compile(program_yaml, output_json, tree)
    except subprocess.CalledProcessError as exc:
        # A baseline artifact is reused whenever its file exists, so a refused
        # compile must not leave a partial one behind.
        output_json.unlink(missing_ok=True)
        detail = (exc.stderr.strip() or exc.stdout.strip()).decode(errors="replace")
        raise RuntimeError(f"engine compile failed for {program_yaml}:\n{detail[:1500]}") from exc
    if tree.layout == "jurisdiction":
        _check_jurisdiction_ids(output_json)


@contextlib.contextmanager
def _cleaned_up_on_failure(scratch: Path) -> Iterator[None]:
    """Remove a scratch tree if staging, patching or compiling it fails.

    The builder raises before it can hand the tree to its caller to remove, and
    a monorepo stage is tens of megabytes.
    """
    try:
        yield
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise


# --- Compile / patch ---------------------------------------------------------


def _staged_rules_trees(*, include_co: bool = False) -> Path:
    """Copy the rules checkouts into a scratch tree under canonical names.

    The engine derives canonical ``us:`` rule ids from a ``rulespec-``
    path component (after resolving symlinks), so compiling from a
    checkout named ``rules-us`` yields an artifact with no absolute
    ids — and every request keyed by legal id then fails. Staging under
    ``rulespec-us`` / ``rulespec-us-co`` keeps ids intact regardless of
    how the local checkout is named. Caller removes the scratch dir.

    A jurisdiction-layout monorepo stages as one ``rulespec-us`` holding only
    ``us/`` (and ``us-co/`` with ``include_co``): those are the jurisdictions
    the three programs read, and the monorepo's other states and tooling would
    only lengthen every reform's copy. Read the result with :func:`_scratch_tree`.
    """
    if RULES_US_DIR.exists() and _rules_layout(RULES_US_DIR) == "jurisdiction":
        return _stage_jurisdiction_trees(include_co=include_co)
    if not RULES_US_DIR.exists():
        raise FileNotFoundError(f"rules-us missing at {RULES_US_DIR}")
    if include_co and not RULES_US_CO_DIR.exists():
        raise FileNotFoundError(f"rules-us-co missing at {RULES_US_CO_DIR}")
    t0 = time.time()
    scratch = Path(tempfile.mkdtemp(prefix="axiom-microsim-rules-"))
    with _cleaned_up_on_failure(scratch):
        shutil.copytree(RULES_US_DIR, scratch / "rulespec-us", symlinks=False)
        if include_co:
            shutil.copytree(RULES_US_CO_DIR, scratch / "rulespec-us-co", symlinks=False)
    sys.stderr.write(f"[timing] stage rules trees: {time.time() - t0:.2f}s\n")
    return scratch


_BASELINE_RULES_SCRATCH: Path | None = None


def _checkout_runs_in_place() -> bool:
    """Whether the engine names modules correctly straight from ``RULES_US_DIR``.

    A flat checkout needs a ``rulespec-`` component in its resolved path, and a
    jurisdiction-layout one must itself be named ``rulespec-us``.
    """
    resolved = RULES_US_DIR.resolve()
    if _rules_layout(RULES_US_DIR) == "flat":
        return any(part.startswith("rulespec-") for part in resolved.parts)
    return resolved.name == "rulespec-us"


def _baseline_rules_tree() -> _RulesTree:
    """A rules-us tree the engine names correctly, for unpatched dense compiles.

    If the checkout already qualifies (Modal), use it as-is; otherwise stage one
    persistent copy per process and reuse it.
    """
    global _BASELINE_RULES_SCRATCH
    if not RULES_US_DIR.exists():
        raise FileNotFoundError(f"rules-us missing at {RULES_US_DIR}")
    if _checkout_runs_in_place():
        if _rules_layout(RULES_US_DIR) == "flat":
            return _RulesTree("flat", RULES_US_DIR, RULES_US_CO_DIR)
        return _RulesTree("jurisdiction", RULES_US_DIR.resolve())
    if _BASELINE_RULES_SCRATCH is None or not _BASELINE_RULES_SCRATCH.exists():
        _BASELINE_RULES_SCRATCH = _staged_rules_trees()
    return _scratch_tree(_BASELINE_RULES_SCRATCH)


def _artifact_for(overrides: list[ParameterOverride] | None) -> tuple[Path, Path | None]:
    """Return ``(artifact_path, scratch_to_clean_or_None)``."""
    if not overrides:
        if not CO_SNAP_BASELINE_ARTIFACT.exists():
            scratch = _staged_rules_trees(include_co=True)
            try:
                ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
                tree = _scratch_tree(scratch)
                _compile_program(
                    tree.repo_dir("rules-us-co") / CO_SNAP_PROGRAM_REL,
                    CO_SNAP_BASELINE_ARTIFACT,
                    tree,
                )
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        return CO_SNAP_BASELINE_ARTIFACT, None

    scratch = _staged_rules_trees(include_co=True)
    with _cleaned_up_on_failure(scratch):
        tree = _scratch_tree(scratch)
        for ov in overrides:
            _patch_yaml(_resolve_override_target(tree.repo_dir(ov.repo), ov.file_relative), ov)

        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        out = ARTIFACTS_DIR / f".tmp-{scratch.name}.compiled.json"
        _compile_program(tree.repo_dir("rules-us-co") / CO_SNAP_PROGRAM_REL, out, tree)
    return out, scratch


def _ctc_artifact_for(overrides: list[ParameterOverride] | None) -> tuple[Path, Path | None]:
    """Compile §24(h) (with optional reform overrides) and return artifact path."""
    if not overrides:
        baseline = ARTIFACTS_DIR / "federal-ctc.compiled.json"
        if not baseline.exists():
            scratch = _staged_rules_trees()
            try:
                ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
                tree = _scratch_tree(scratch)
                _compile_program(tree.repo_dir("rules-us") / FED_CTC_PROGRAM_REL, baseline, tree)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        return baseline, None

    scratch = _staged_rules_trees()
    with _cleaned_up_on_failure(scratch):
        tree = _scratch_tree(scratch)
        dst = tree.repo_dir("rules-us")
        for ov in overrides:
            if ov.repo != "rules-us":
                raise ValueError(f"federal-ctc overrides must target rules-us, got {ov.repo}")
            _patch_yaml(_resolve_override_target(dst, ov.file_relative), ov)

        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        out = ARTIFACTS_DIR / f".tmp-{scratch.name}.compiled.json"
        _compile_program(dst / FED_CTC_PROGRAM_REL, out, tree)
    return out, scratch


_CTC_REQUEST_CACHE = _BoundedRequestCache()


def _ctc_layout(artifact_path: Path) -> RelationLayout:
    return relation_layout_for_artifact(
        artifact_path, FED_CTC_RELATION_NAME, owner_kind=TAX_UNIT, member_kind=PERSON
    )


def _build_ctc_request_bytes(
    projection: FedCtcProjection,
    period_year: int,
    output_names: tuple[str, ...],
    cache_key: tuple | None = None,
    *,
    layout: RelationLayout,
) -> bytes:
    """Build + encode the §24(h) request once per (state, period, outputs,
    tuple order). Reform calls reuse this — only the artifact path changes
    between baseline and reform, not the inputs. ``layout`` is the tuple
    order read from the artifact the request will run against."""
    _check_layout(layout, FED_CTC_RELATION_NAME, TAX_UNIT, PERSON)
    if cache_key is not None:
        cache_key = (*cache_key, layout.slot_kinds)
        cached = _CTC_REQUEST_CACHE.get(cache_key)
        if cached is not None:
            return cached

    interval = {"start": f"{period_year}-01-01", "end": f"{period_year}-12-31"}
    period = {"period_kind": "tax_year", "start": interval["start"], "end": interval["end"]}
    output_ids = [FED_CTC_OUTPUT_IDS[n] for n in output_names]

    inputs: list[dict] = []
    relations: list[dict] = []
    queries: list[dict] = []

    for tu_idx in range(projection.n_tax_units):
        tu_id = f"tu{tu_idx}"
        for full_id, column in projection.tax_unit_inputs.items():
            inputs.append(
                {
                    "name": full_id,
                    "entity": TAX_UNIT,
                    "entity_id": tu_id,
                    "interval": interval,
                    "value": _scalar_value(column[tu_idx]),
                }
            )
        queries.append({"entity_id": tu_id, "period": period, "outputs": output_ids})

    pos_in_sorted = np.arange(projection.n_persons)
    tu_for_person = np.searchsorted(projection.relation_offsets, pos_in_sorted, side="right") - 1

    for sorted_p_idx in range(projection.n_persons):
        person_id = f"p{sorted_p_idx}"
        tu_idx = int(tu_for_person[sorted_p_idx])
        tu_id = f"tu{tu_idx}"
        for full_id, column in projection.person_inputs.items():
            inputs.append(
                {
                    "name": full_id,
                    "entity": PERSON,
                    "entity_id": person_id,
                    "interval": interval,
                    "value": _scalar_value(column[sorted_p_idx]),
                }
            )
        for full_id, column in projection.tax_unit_inputs.items():
            inputs.append(
                {
                    "name": full_id,
                    "entity": PERSON,
                    "entity_id": person_id,
                    "interval": interval,
                    "value": _scalar_value(column[tu_idx]),
                }
            )
        relations.append(
            {
                "name": FED_CTC_RELATION_NAME,
                "tuple": layout.tuple_for(owner_id=tu_id, member_id=person_id),
                "interval": interval,
            }
        )

    request = {
        "mode": "fast",
        "dataset": {"inputs": inputs, "relations": relations},
        "queries": queries,
    }
    encoded = orjson.dumps(request)
    if cache_key is not None:
        _CTC_REQUEST_CACHE[cache_key] = encoded
    return encoded


def _execute_ctc(
    projection: FedCtcProjection,
    artifact_path: Path,
    period_year: int,
    output_names: tuple[str, ...],
    cache_key: tuple | None = None,
) -> dict[str, np.ndarray]:
    """Build a CompiledExecutionRequest for §24(h) and run it."""
    t0 = time.time()
    request_bytes = _build_ctc_request_bytes(
        projection,
        period_year,
        output_names,
        cache_key=cache_key,
        layout=_ctc_layout(artifact_path),
    )
    sys.stderr.write(f"[timing] ctc build request: {time.time() - t0:.2f}s\n")

    t0 = time.time()
    proc = subprocess.run(
        [str(ENGINE_BIN), "run-compiled", "--artifact", str(artifact_path)],
        input=request_bytes,
        capture_output=True,
    )
    sys.stderr.write(f"[timing] ctc engine run: {time.time() - t0:.2f}s\n")
    if proc.returncode != 0:
        raise RuntimeError(f"engine failed:\n{proc.stderr.strip()[:1500]}")
    response = orjson.loads(proc.stdout)

    id_to_name = {v: k for k, v in FED_CTC_OUTPUT_IDS.items()}
    arrays = {n: np.zeros(projection.n_tax_units, dtype=np.float64) for n in output_names}
    for qr in response["results"]:
        eid = qr["entity_id"]
        if not eid.startswith("tu"):
            continue
        idx = int(eid[2:])
        for key, out in qr["outputs"].items():
            name = id_to_name.get(key, key)
            if name not in arrays:
                continue
            if out["kind"] == "scalar":
                v = out["value"]
                if v["kind"] in ("decimal", "integer"):
                    arrays[name][idx] = float(v["value"])
                elif v["kind"] == "bool":
                    arrays[name][idx] = 1.0 if v["value"] else 0.0
    return arrays


def _fed_artifact_for(overrides: list[ParameterOverride] | None) -> tuple[Path, Path | None]:
    """Compile §1(j) (with optional reform overrides) and return artifact path."""
    if not overrides:
        baseline = ARTIFACTS_DIR / "federal-income-tax.compiled.json"
        if not baseline.exists():
            scratch = _staged_rules_trees()
            try:
                ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
                tree = _scratch_tree(scratch)
                _compile_program(
                    tree.repo_dir("rules-us") / FED_INCOME_TAX_PROGRAM_REL, baseline, tree
                )
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
        return baseline, None

    # Reform: copy the rules-us tree, patch, recompile.
    scratch = _staged_rules_trees()
    with _cleaned_up_on_failure(scratch):
        tree = _scratch_tree(scratch)
        dst = tree.repo_dir("rules-us")
        for ov in overrides:
            if ov.repo != "rules-us":
                raise ValueError(
                    f"federal-income-tax reform overrides must target rules-us, got {ov.repo}"
                )
            _patch_yaml(_resolve_override_target(dst, ov.file_relative), ov)

        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        out = ARTIFACTS_DIR / f".tmp-{scratch.name}.compiled.json"
        _compile_program(dst / FED_INCOME_TAX_PROGRAM_REL, out, tree)
    return out, scratch


def _execute_fed_income_tax(
    projection: FedIncomeTaxProjection,
    artifact_path: Path,
    period_year: int,
    output_names: tuple[str, ...],
) -> dict[str, np.ndarray]:
    """Build a CompiledExecutionRequest for §1(j) and run it."""
    interval = {"start": f"{period_year}-01-01", "end": f"{period_year}-12-31"}
    period = {"period_kind": "tax_year", "start": interval["start"], "end": interval["end"]}

    output_ids = [FED_INCOME_TAX_OUTPUT_IDS[n] for n in output_names]

    inputs: list[dict] = []
    queries: list[dict] = []
    for tu_idx in range(projection.n_tax_units):
        tu_id = f"tu{tu_idx}"
        for full_input_id, column in projection.inputs.items():
            inputs.append(
                {
                    "name": full_input_id,
                    "entity": TAX_UNIT,
                    "entity_id": tu_id,
                    "interval": interval,
                    "value": _scalar_value(column[tu_idx]),
                }
            )
        queries.append({"entity_id": tu_id, "period": period, "outputs": output_ids})

    request = {
        "mode": "fast",
        "dataset": {"inputs": inputs, "relations": []},
        "queries": queries,
    }

    proc = subprocess.run(
        [str(ENGINE_BIN), "run-compiled", "--artifact", str(artifact_path)],
        input=orjson.dumps(request),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"engine failed:\n{proc.stderr.strip()[:1500]}")
    response = orjson.loads(proc.stdout)

    id_to_name = {v: k for k, v in FED_INCOME_TAX_OUTPUT_IDS.items()}
    arrays = {n: np.zeros(projection.n_tax_units, dtype=np.float64) for n in output_names}
    for qr in response["results"]:
        eid = qr["entity_id"]
        if not eid.startswith("tu"):
            continue
        idx = int(eid[2:])
        for key, out in qr["outputs"].items():
            name = id_to_name.get(key, key)
            if name not in arrays:
                continue
            if out["kind"] == "scalar":
                v = out["value"]
                if v["kind"] in ("decimal", "integer"):
                    arrays[name][idx] = float(v["value"])
                elif v["kind"] == "bool":
                    arrays[name][idx] = 1.0 if v["value"] else 0.0
    return arrays


def _compile(program_yaml: Path, output_json: Path, tree: _RulesTree) -> None:
    """Run :func:`_compile_command`; :func:`_compile_program` reports failures."""
    if not ENGINE_BIN.exists():
        raise FileNotFoundError(
            f"Engine binary missing at {ENGINE_BIN}. Run scripts/setup_engine.sh once."
        )
    t0 = time.time()
    subprocess.run(
        _compile_command(program_yaml, output_json, tree),
        check=True,
        capture_output=True,
    )
    sys.stderr.write(f"[timing] engine compile {program_yaml.name}: {time.time() - t0:.2f}s\n")


# --- Execute -----------------------------------------------------------------

_CO_SNAP_REQUEST_CACHE = _BoundedRequestCache()


def _execute_compiled(
    projection: CoSnapProjection,
    artifact_path: Path,
    period_year: int,
    output_names: tuple[str, ...],
    cache_key: tuple | None = None,
) -> dict[str, np.ndarray]:
    output_ids = [DEFAULT_OUTPUT_IDS[n] for n in output_names]
    layout = _co_snap_layout(artifact_path)
    bridge_cache_key = None
    request_bytes = None
    if cache_key is not None:
        cache_key = (*cache_key, layout.slot_kinds)
        # Plain inputs are shared across reforms. Bridged inputs include a
        # deduction computed by this artifact and engine, so track both
        # (reforms use temporary paths; a baseline can be rebuilt in place).
        bridge_cache_key = (
            *cache_key,
            "shelter-bridge",
            sha256(artifact_path.read_bytes()).digest(),
            file_identity(ENGINE_BIN),
        )
        request_bytes = _CO_SNAP_REQUEST_CACHE.get(bridge_cache_key)
        if request_bytes is None:
            request_bytes = _CO_SNAP_REQUEST_CACHE.get(cache_key)
    if request_bytes is None:
        request = _build_compiled_request(projection, period_year, output_ids, layout=layout)
        request_bytes = orjson.dumps(request)
        if cache_key is not None:
            _CO_SNAP_REQUEST_CACHE[cache_key] = request_bytes

    proc = subprocess.run(
        [str(ENGINE_BIN), "run-compiled", "--artifact", str(artifact_path)],
        input=request_bytes,
        capture_output=True,
    )
    if proc.returncode != 0 and b"missing input `snap_excess_shelter_deduction`" in proc.stderr:
        request_bytes = _build_co_snap_shelter_bridge_request_bytes(
            projection, artifact_path, period_year, output_ids, layout=layout
        )
        if bridge_cache_key is not None:
            _CO_SNAP_REQUEST_CACHE[bridge_cache_key] = request_bytes
        proc = subprocess.run(
            [str(ENGINE_BIN), "run-compiled", "--artifact", str(artifact_path)],
            input=request_bytes,
            capture_output=True,
        )
    if proc.returncode != 0:
        raise RuntimeError(f"engine failed:\n{proc.stderr.strip()}")
    response = orjson.loads(proc.stdout)
    id_to_name = {DEFAULT_OUTPUT_IDS[n]: n for n in output_names}
    return _collect_outputs(response, projection.n_households, output_names, id_to_name)


def _co_snap_layout(artifact_path: Path) -> RelationLayout:
    return relation_layout_for_artifact(
        artifact_path, CO_SNAP_RELATION_NAME, owner_kind=HOUSEHOLD, member_kind=PERSON
    )


def _build_co_snap_shelter_bridge_request_bytes(
    projection: CoSnapProjection,
    artifact_path: Path,
    period_year: int,
    output_ids: list[str],
    *,
    layout: RelationLayout,
) -> bytes:
    """Bind CO's shelter deduction into the imported federal SNAP input.

    The pinned rules-us module `7/2014/e/6/A` exposes
    `snap_excess_shelter_deduction` as a module-local input. Colorado computes
    the value as `excess_shelter_deduction`, so if the compiled artifact asks
    for the federal input we compute the Colorado output first and retry with
    the federal input populated.
    """
    bridge_request = _build_compiled_request(
        projection, period_year, [CO_SNAP_EXCESS_SHELTER_OUTPUT], layout=layout
    )
    bridge_proc = subprocess.run(
        [str(ENGINE_BIN), "run-compiled", "--artifact", str(artifact_path)],
        input=orjson.dumps(bridge_request),
        capture_output=True,
    )
    if bridge_proc.returncode != 0:
        raise RuntimeError(
            f"engine failed while computing CO SNAP shelter bridge:\n{bridge_proc.stderr.strip()}"
        )
    bridge_response = orjson.loads(bridge_proc.stdout)
    shelter = _collect_outputs(
        bridge_response,
        projection.n_households,
        ("excess_shelter_deduction",),
        {CO_SNAP_EXCESS_SHELTER_OUTPUT: "excess_shelter_deduction"},
    )["excess_shelter_deduction"]
    request = _build_compiled_request(
        projection,
        period_year,
        output_ids,
        extra_household_inputs={FED_SNAP_EXCESS_SHELTER_INPUT: shelter},
        layout=layout,
    )
    return orjson.dumps(request)


def _build_compiled_request(
    proj: CoSnapProjection,
    period_year: int,
    output_ids: list[str],
    extra_household_inputs: dict[str, np.ndarray] | None = None,
    *,
    layout: RelationLayout,
) -> dict:
    """``layout`` is the tuple order read from the artifact the request runs against."""
    _check_layout(layout, CO_SNAP_RELATION_NAME, HOUSEHOLD, PERSON)
    # SNAP is calculated monthly. Use January of the requested year as the
    # representative month — the run is interpreted as "what would each
    # household receive in this month under current rules."
    interval = {"start": f"{period_year}-01-01", "end": f"{period_year}-01-31"}
    period = {
        "period_kind": "month",
        "start": f"{period_year}-01-01",
        "end": f"{period_year}-01-31",
    }

    inputs: list[dict] = []
    relations: list[dict] = []
    queries: list[dict] = []

    hh_slots, person_slots = _slots()

    # Household-level inputs. The engine requires every slot in the schema
    # to be supplied; for those we have ECPS data for, use the projected
    # value, otherwise fall back to the slot's compiled default.
    for h_idx in range(proj.n_households):
        hh_id = f"h{h_idx}"
        for slot in hh_slots:
            value = (
                proj.household_inputs[slot.name][h_idx]
                if slot.name in proj.household_inputs
                else slot.default
            )
            inputs.append(_input_record(_input_id(slot.name), HOUSEHOLD, hh_id, interval, value))
        for input_id, values in (extra_household_inputs or {}).items():
            inputs.append(_input_record(input_id, HOUSEHOLD, hh_id, interval, values[h_idx]))
        queries.append(
            {
                "entity_id": hh_id,
                "period": period,
                "outputs": output_ids,
            }
        )

    # Person-level inputs + member_of_household relations.
    person_to_hh = (
        np.searchsorted(proj.relation_offsets, np.arange(proj.n_persons), side="right") - 1
    )
    for p_idx in range(proj.n_persons):
        person_id = f"p{p_idx}"
        hh_id = f"h{int(person_to_hh[p_idx])}"
        for slot in person_slots:
            value = (
                proj.person_inputs[slot.name][p_idx]
                if slot.name in proj.person_inputs
                else slot.default
            )
            inputs.append(_input_record(_input_id(slot.name), PERSON, person_id, interval, value))
        relations.append(
            {
                "name": CO_SNAP_RELATION_NAME,
                "tuple": layout.tuple_for(owner_id=hh_id, member_id=person_id),
                "interval": interval,
            }
        )

    return {
        "mode": "fast",
        "dataset": {"inputs": inputs, "relations": relations},
        "queries": queries,
    }


def _check_layout(layout: RelationLayout, relation: str, owner_kind: str, member_kind: str) -> None:
    """The layout must describe this relation and the kinds the inputs are labelled with."""
    if (layout.relation, layout.owner_kind, layout.member_kind) != (
        relation,
        owner_kind,
        member_kind,
    ):
        raise ValueError(
            f"tuple layout for {layout.relation!r} ({layout.owner_kind}, {layout.member_kind}) "
            f"does not describe {relation!r} ({owner_kind}, {member_kind})"
        )


def _input_record(name: str, entity: str, entity_id: str, interval: dict, value) -> dict:
    return {
        "name": name,
        "entity": entity,
        "entity_id": entity_id,
        "interval": interval,
        "value": _scalar_value(value),
    }


def _scalar_value(value) -> dict:
    """Encode a numpy / python scalar as the engine's tagged scalar JSON."""
    # Order matters: bool must come before int (numpy's bool is also int).
    if isinstance(value, (np.bool_, bool)):
        return {"kind": "bool", "value": bool(value)}
    if isinstance(value, (np.integer,)):
        return {"kind": "integer", "value": int(value)}
    if isinstance(value, int):
        return {"kind": "integer", "value": value}
    if isinstance(value, np.datetime64):
        return {"kind": "date", "value": str(value.astype("datetime64[D]"))}
    if isinstance(value, date):
        return {"kind": "date", "value": value.isoformat()}
    if isinstance(value, (np.floating, float)):
        return {"kind": "decimal", "value": f"{float(value):.6f}"}
    if isinstance(value, str):
        # Defaults like "2026-01-01" come through as strings; keep the kind
        # consistent with the slot dtype when we know it. For now treat any
        # 10-char ISO date as date, otherwise text.
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            return {"kind": "date", "value": value}
        return {"kind": "text", "value": value}
    raise TypeError(f"unsupported scalar type {type(value)} ({value!r})")


def _collect_outputs(
    response: dict,
    n_households: int,
    output_names: tuple[str, ...],
    id_to_name: dict[str, str],
) -> dict[str, np.ndarray]:
    arrays = {name: np.zeros(n_households, dtype=np.float64) for name in output_names}

    for query_result in response["results"]:
        entity_id = query_result["entity_id"]
        if not entity_id.startswith("h"):
            continue
        h_idx = int(entity_id[1:])
        for key, out in query_result["outputs"].items():
            # Engine echoes the absolute id back as the dict key.
            name = id_to_name.get(key, key)
            if name not in arrays:
                continue
            if out["kind"] == "scalar":
                v = out["value"]
                if v["kind"] in ("decimal", "integer"):
                    arrays[name][h_idx] = float(v["value"])
                elif v["kind"] == "bool":
                    arrays[name][h_idx] = 1.0 if v["value"] else 0.0
            elif out["kind"] == "judgment":
                arrays[name][h_idx] = {"holds": 1.0, "not_holds": 0.0, "undetermined": -1.0}[
                    out["outcome"]
                ]
    return arrays


# --- YAML patching -----------------------------------------------------------


def _resolve_override_target(root: Path, file_relative: str) -> Path:
    """Resolve ``file_relative`` against ``root``, refusing to leave it.

    ``file_relative`` arrives from the HTTP surface, so it is untrusted. Plain
    ``root / file_relative`` is not safe: an absolute path silently discards
    ``root`` entirely, and ``..`` segments walk out of it. Resolve the joined
    path and require the result to stay under the resolved root, which also
    catches escapes through a symlinked rule file.
    """
    if not file_relative or Path(file_relative).is_absolute():
        raise ValueError(f"file_relative must be a relative path, got {file_relative!r}")
    if ".." in Path(file_relative).parts:
        raise ValueError(f"file_relative must not contain '..', got {file_relative!r}")

    resolved_root = root.resolve()
    target = (resolved_root / file_relative).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"file_relative escapes the rules root: {file_relative!r}")
    return target


def _patch_yaml(path: Path, override: ParameterOverride) -> None:
    yaml = YAML()
    yaml.preserve_quotes = True
    with path.open() as f:
        doc = yaml.load(f)

    rule = next((r for r in doc.get("rules", []) if r.get("name") == override.parameter), None)
    if rule is None:
        raise KeyError(f"parameter {override.parameter!r} not in {path}")
    versions = rule.get("versions") or []
    if not versions:
        raise ValueError(f"parameter {override.parameter!r} has no versions")
    version = versions[0]

    if override.patch_kind == "scale_values":
        if "values" not in version:
            raise ValueError(f"{override.parameter} has no values to scale")
        for k in version["values"]:
            scaled = version["values"][k] * (
                1.0 if override.multiplier is None else override.multiplier
            )
            # Preserve rate-style decimals, round money-style integers.
            # Heuristic: if the original was an int and the scale stays
            # whole-cent-ish, round to int; otherwise keep float precision.
            original = version["values"][k]
            if isinstance(original, int) and abs(scaled - round(scaled)) < 0.5:
                version["values"][k] = round(scaled)
            else:
                version["values"][k] = round(scaled, 6)
    elif override.patch_kind == "set_values":
        version.setdefault("values", {})
        for k, v in (override.values or {}).items():
            version["values"][k] = v
    elif override.patch_kind == "scale_formula":
        try:
            n = float(str(version["formula"]))
        except (KeyError, ValueError) as exc:
            raise ValueError(
                f"scale_formula needs a numeric-literal formula on {override.parameter}"
            ) from exc
        multiplier = 1.0 if override.multiplier is None else override.multiplier
        version["formula"] = str(round(n * multiplier, 2))
    elif override.patch_kind == "set_formula":
        version["formula"] = override.formula

    with path.open("w") as f:
        yaml.dump(doc, f)
