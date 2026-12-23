"""Modal deployment for axiom-microsim.

Hosts the FastAPI app from ``axiom_microsim.server``, which carries
three programs (CO SNAP, federal income tax §1(j), federal CTC §24(h))
plus a live PolicyEngine comparison endpoint. Image bundles:

  - ``axiom-rules-engine`` Rust binary
  - ``rules-us`` + ``rules-us-co`` rulespec trees (pinned commits)
  - Pre-compiled artifacts for all three programs
  - The dense PyO3 binding (built with maturin)
  - ``policyengine_us`` + ``policyengine_core`` for the /compare endpoint

Same wire shape as ``uvicorn axiom_microsim.server:app`` locally — the
Vercel app reads ``AXIOM_MICROSIM_URL`` and POSTs there.

Deploy::

    modal deploy modal_app.py

First deploy is heavy (~10-15 min) because of the Rust build + PE
install. Subsequent deploys reuse cached layers unless ``ENGINE_VERSION``,
any pinned SHA or ``modal-constraints.txt`` changes.
"""

from __future__ import annotations

import modal


app = modal.App("axiom-microsim")

# Bump when any pinned SHA below changes so the layer rebuilds.
ENGINE_VERSION = "v0.2.4-co-snap-artifact"

# Pinned SHAs.
# rules-us at current main — has §1(j), §24(h), §32, §63 etc. that we need.
# rules-us-co pinned back to the SHA axiom-co-snap uses; current main has
# a YAML formula with `\` syntax the engine doesn't yet parse.
AXIOM_RULES_ENGINE_SHA = "f2412104e45c49d5b90818da38211fac70419d52"
RULESPEC_US_SHA = "d9a03f172d5d2753ec3557b4e56f778f7f72b819"
RULESPEC_US_CO_SHA = "ba00673d73c19f262d542cfa597b0b365a1313b7"
CO_SNAP_PROGRAM_REL = "policies/cdhs/snap/fy-2026-benefit-calculation.yaml"

# Python packages. modal-constraints.txt holds the versions the live server
# runs, and PIP_CONSTRAINT below makes every pip install in the image obey it.
# PyPI no longer lists policyengine-us 1.755.5 but still serves its files, so
# the wheel is named by address, and pip checks the hash. A newer version moves
# the /compare numbers: change it on purpose, with web/src/lib/pins.ts.
PIP_CONSTRAINTS = "/opt/modal-constraints.txt"
POLICYENGINE_US_VERSION = "1.755.5"
POLICYENGINE_US_WHEEL = (
    "https://files.pythonhosted.org/packages/e3/d4/"
    "5132f57a14079281df72d373acb9213364ebaf133ef5b2b02d5006d51b3d/"
    "policyengine_us-1.755.5-py3-none-any.whl"
    "#sha256=ea947da20f9d99816070fef8056a64d3ad4d044e1dbe913bb6a6f77e2b98c48d"
)

PROGRAMS_TO_COMPILE: dict[str, tuple[str, str]] = {
    # slug → (in-image dir, program path within repo)
    # NOTE: dir names use the `rulespec-` prefix the engine expects per
    # commit b95c73f ("Rename RuleSpec engine repo bindings"). Even
    # though the GitHub repos are named `rules-us` / `rules-us-co`, the
    # engine's import resolver looks for `rulespec-{prefix}` siblings.
    "co-snap": ("rulespec-us-co", CO_SNAP_PROGRAM_REL),
    "federal-income-tax": ("rulespec-us", "statutes/26/1/j.yaml"),
    "federal-ctc": ("rulespec-us", "statutes/26/24/h.yaml"),
}

# Population data lives on a Modal Volume so cold starts don't pay the
# download. Migrated 2026-07-02 (plan A2) from the legacy Enhanced CPS
# (policyengine-us-data) to the pinned **populace** artifact.
#
# Populate once with the pinned dense release (see populace_loader.py for
# why the dense f0af251 pin and NOT HF `latest`/the #278 sparse artifact):
#
#   REV=populace-us-2024-f0af251-703bd81a565c-20260620T201958Z
#   huggingface-cli download policyengine/populace-us populace_us_2024.h5 \
#     --repo-type dataset --revision "$REV" --local-dir /tmp/pop
#   modal volume put axiom-microsim-populace /tmp/pop/populace_us_2024.h5
#
# MIGRATION NOTE: the old `axiom-microsim-ecps` volume (holding
# enhanced_cps_2024.h5) is retired. Do not repopulate it. The container
# reads the populace file via AXIOM_POPULACE_US_H5 below, which the loader
# sha256-verifies against the pin on first read.
POPULACE_VOLUME = modal.Volume.from_name(
    "axiom-microsim-populace", create_if_missing=True
)
POPULACE_MOUNT = "/data/populace"
POPULACE_FILENAME = "populace_us_2024.h5"


_compile_cmds = [
    f"/opt/axiom-rules-engine/target/release/axiom-rules-engine compile "
    f"--program /opt/{repo}/{path} "
    f"--output /opt/artifacts/{slug}.compiled.json"
    for slug, (repo, path) in PROGRAMS_TO_COMPILE.items()
]


image = (
    # Must match `requires-python` in pyproject.toml. CI tests only that
    # version, so a mismatch here means CI-green code can fail at import on
    # Modal (e.g. PEP 758 parenless `except` parses on 3.14, SyntaxErrors on
    # 3.13). tests/test_runtime_consistency.py (run by the pytest step of
    # ci.yml's test job) enforces this equality.
    modal.Image.debian_slim(python_version="3.14")
    .apt_install(
        "git", "curl", "build-essential", "pkg-config", "libssl-dev", "ca-certificates",
    )
    .run_commands(
        "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs "
        "| sh -s -- -y --default-toolchain stable --profile minimal",
    )
    .run_commands(
        f"echo 'engine: {ENGINE_VERSION}'",
        # Engine + rulespec checkouts at pinned SHAs. Clone as
        # `rulespec-us` / `rulespec-us-co` so the engine's import
        # resolver finds them via ancestor traversal.
        "git clone https://github.com/TheAxiomFoundation/axiom-rules-engine.git /opt/axiom-rules-engine",
        f"cd /opt/axiom-rules-engine && git checkout {AXIOM_RULES_ENGINE_SHA}",
        "git clone https://github.com/TheAxiomFoundation/rules-us.git /opt/rulespec-us",
        f"cd /opt/rulespec-us && git checkout {RULESPEC_US_SHA}",
        "git clone https://github.com/TheAxiomFoundation/rules-us-co.git /opt/rulespec-us-co",
        f"cd /opt/rulespec-us-co && git checkout {RULESPEC_US_CO_SHA}",
        # Build the Rust CLI binary.
        ". $HOME/.cargo/env && cd /opt/axiom-rules-engine && cargo build --release",
        # Compile every program's baseline artifact.
        "mkdir -p /opt/artifacts",
        *_compile_cmds,
    )
    .add_local_dir(
        "engine/artifacts", "/opt/artifacts",
        ignore=["federal-*.compiled.json"],
        copy=True,
    )
    .add_local_file("modal-constraints.txt", PIP_CONSTRAINTS, copy=True)
    .env({"PIP_CONSTRAINT": PIP_CONSTRAINTS})
    .pip_install(
        "fastapi>=0.110",
        "uvicorn>=0.27",
        "pydantic>=2.6",
        "h5py>=3.10",
        "numpy>=1.26",
        "pandas>=2.1",
        "ruamel.yaml>=0.18",
        "maturin>=1.7",
    )
    .run_commands(
        # Install the axiom-rules-engine Python package + dense PyO3 ext.
        ". $HOME/.cargo/env && "
        "pip install /opt/axiom-rules-engine/python && "
        "maturin build --release --manifest-path /opt/axiom-rules-engine/python-ext/Cargo.toml --out /tmp/wheels && "
        "pip install /tmp/wheels/*.whl",
    )
    .pip_install(
        # PolicyEngine — used by /compare for live oracle comparison.
        f"policyengine-us @ {POLICYENGINE_US_WHEEL}",
        "policyengine-core",
    )
    .add_local_dir(
        ".", "/opt/axiom-microsim",
        ignore=[
            ".git/**",
            "**/node_modules",
            "**/.next",
            "web/**",
            ".venv/**",
            "engine/**",
        ],
        # copy=True so we can run `pip install /opt/axiom-microsim` after.
        # Without it Modal mounts the dir at container startup, but build
        # steps can't see it.
        copy=True,
    )
    # pip enforces `requires-python` here, so an image built on the wrong
    # Python fails at build time, not at import. Keep it that way.
    .run_commands("pip install /opt/axiom-microsim")
    .env({
        "AXIOM_ARTIFACTS_DIR": "/opt/artifacts",
        "AXIOM_RULES_US_DIR": "/opt/rulespec-us",
        "AXIOM_RULES_US_CO_DIR": "/opt/rulespec-us-co",
        "AXIOM_RULES_ENGINE_BINARY": "/opt/axiom-rules-engine/target/release/axiom-rules-engine",
        # Population source: the pinned populace artifact on the Volume.
        # The loader sha256-verifies this against the pin before reading.
        # (AXIOM_ECPS_PATH is intentionally NOT set — that legacy escape
        # hatch would force the deprecated Enhanced CPS path.)
        "AXIOM_POPULACE_US_H5": f"{POPULACE_MOUNT}/{POPULACE_FILENAME}",
        # /compare subprocesses into a Python with policyengine_us. In
        # Modal that's the SAME interpreter the FastAPI app runs in.
        "AXIOM_PE_PYTHON": "/usr/local/bin/python",
        "AXIOM_PE_SCRIPT": "/opt/axiom-microsim/scripts/compute_pe_one.py",
        # Precompute the three default baselines (incl. the slow PE ones)
        # when a container starts, so clicks after that hit the caches.
        "AXIOM_PREWARM": "1",
    })
)


@app.function(
    image=image,
    volumes={POPULACE_MOUNT: POPULACE_VOLUME},
    # The server reuses cached baselines and computes only missing results.
    # Allow more time than the 800s Vercel cap for /compare.
    timeout=900,
    memory=8192,
    # Reserve CPU for the calculations behind PolicyEngine comparisons.
    cpu=8.0,
    # A minimum of one container bills around the clock, even without requests.
    # An idle container can stay up for scaledown_window seconds after its last
    # request so nearby requests can reuse it. A request after scale-down
    # incurs a cold start.
    min_containers=0,
    # Each container holds four inputs and eight CPUs; cap public load at two containers.
    max_containers=2,
    scaledown_window=900,
)
# Let /microsim requests run while /compare is busy.
@modal.concurrent(max_inputs=4)
@modal.asgi_app()
def web():
    from axiom_microsim.server import app as fastapi_app
    return fastapi_app
