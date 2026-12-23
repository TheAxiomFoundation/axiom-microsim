"""Keep frontend as-of pin constants in sync with modal_app.py and populace_loader.py."""

from __future__ import annotations

import ast
from datetime import datetime
import re
from pathlib import Path

from axiom_microsim.data import populace_loader

REPO_ROOT = Path(__file__).resolve().parent.parent
MODAL_APP = REPO_ROOT / "modal_app.py"
WEB_PINS = REPO_ROOT / "web" / "src" / "lib" / "pins.ts"
WEB_PAGE = REPO_ROOT / "web" / "src" / "app" / "page.tsx"
WEB_METHODOLOGY = REPO_ROOT / "web" / "src" / "app" / "methodology" / "page.tsx"


def _modal_string_constants() -> dict[str, str]:
    tree = ast.parse(MODAL_APP.read_text(encoding="utf-8"))
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if (
                isinstance(target, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                constants[target.id] = node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[node.target.id] = node.value.value
    return constants


def _ts_string_constants(source: str) -> dict[str, str]:
    pattern = re.compile(
        r'^\s*export const ([A-Z0-9_]+)\s*=\s*"([^"]+)";',
        re.MULTILINE,
    )
    return dict(pattern.findall(source))


def test_frontend_pins_match_modal_and_populace_loader() -> None:
    modal_consts = _modal_string_constants()
    ts_consts = _ts_string_constants(WEB_PINS.read_text(encoding="utf-8"))

    for name in (
        "ENGINE_VERSION",
        "AXIOM_RULES_ENGINE_SHA",
        "RULESPEC_US_SHA",
        "RULESPEC_US_CO_SHA",
        "POLICYENGINE_US_VERSION",
    ):
        assert ts_consts[name] == modal_consts[name], f"{name} drifted from modal_app.py"

    assert populace_loader.POPULACE_US_BUILT_WITH.startswith("policyengine-us==")
    assert ts_consts["POPULACE_US_REVISION"] == populace_loader.POPULACE_US_REVISION
    assert ts_consts["POPULACE_US_BUILT_WITH"] == populace_loader.POPULACE_US_BUILT_WITH
    datetime.strptime(ts_consts["RULES_PIN_DATE"], "%B %d, %Y")


def _image_calls() -> list[ast.Call]:
    """The image's build steps in modal_app.py, first step first."""
    tree = ast.parse(MODAL_APP.read_text(encoding="utf-8"))
    [node] = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "image"
    ]
    calls = []
    while isinstance(node, ast.Call):
        calls.append(node)
        node = node.func.value
    return calls[::-1]


def test_every_pip_install_obeys_the_pinned_versions() -> None:
    steps = [ast.unparse(call.func).rsplit(".", 1)[-1] for call in _image_calls()]
    texts = [
        ast.unparse(ast.Tuple(call.args + [k.value for k in call.keywords]))
        for call in _image_calls()
    ]
    pinned = next(i for i, text in enumerate(texts) if "'PIP_CONSTRAINT': PIP_CONSTRAINTS" in text)
    copied = next(i for i, text in enumerate(texts) if "'modal-constraints.txt'" in text)
    installs = [
        i
        for i, (step, text) in enumerate(zip(steps, texts, strict=True))
        if step == "pip_install" or "pip install" in text
    ]
    assert len(installs) == 4
    assert copied < pinned < min(installs)
    assert steps[copied] == "add_local_file" and "PIP_CONSTRAINTS" in texts[copied]


def test_pinned_versions_are_exact() -> None:
    lines = [
        line
        for line in (REPO_ROOT / "modal-constraints.txt").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", line) for line in lines)
    names = [re.sub(r"[-_.]+", "-", line.split("==")[0]).lower() for line in lines]
    assert len(names) == len(set(names))
    # policyengine-us comes from the wheel address in modal_app.py instead.
    assert "policyengine-us" not in names
    assert {"policyengine-core", "numpy", "pandas", "h5py", "tables", "fastapi"} <= set(names)


def test_policyengine_wheel_is_the_pinned_version() -> None:
    constants = _modal_string_constants()
    version, wheel = constants["POLICYENGINE_US_VERSION"], constants["POLICYENGINE_US_WHEEL"]
    assert re.fullmatch(
        rf"https://files\.pythonhosted\.org/packages/[0-9a-f/]+/"
        rf"policyengine_us-{re.escape(version)}-py3-none-any\.whl#sha256=[0-9a-f]{{64}}",
        wheel,
    )


def test_pages_render_as_of_lines() -> None:
    page_src = WEB_PAGE.read_text(encoding="utf-8")
    methodology_src = WEB_METHODOLOGY.read_text(encoding="utf-8")

    assert "{MICROSIM_AS_OF_LINE}" in page_src
    assert "{currentLawAsOfLine(YEAR)}" in page_src
    assert "{MICROSIM_AS_OF_LINE}" in methodology_src
