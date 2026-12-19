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
    modal_source = MODAL_APP.read_text(encoding="utf-8")
    modal_consts = _modal_string_constants()
    ts_consts = _ts_string_constants(WEB_PINS.read_text(encoding="utf-8"))

    for name in (
        "ENGINE_VERSION",
        "AXIOM_RULES_ENGINE_SHA",
        "RULESPEC_US_SHA",
        "RULESPEC_US_CO_SHA",
    ):
        assert ts_consts[name] == modal_consts[name], f"{name} drifted from modal_app.py"

    assert populace_loader.POPULACE_US_BUILT_WITH.startswith("policyengine-us==")
    assert ts_consts["POPULACE_US_REVISION"] == populace_loader.POPULACE_US_REVISION
    assert ts_consts["POPULACE_US_BUILT_WITH"] == populace_loader.POPULACE_US_BUILT_WITH
    datetime.strptime(ts_consts["RULES_PIN_DATE"], "%B %d, %Y")
    assert '"policyengine_us>=1.0"' in modal_source, (
        "policyengine_us comparison spec changed in modal_app.py; update MICROSIM_AS_OF_LINE"
    )


def test_pages_render_as_of_lines() -> None:
    page_src = WEB_PAGE.read_text(encoding="utf-8")
    methodology_src = WEB_METHODOLOGY.read_text(encoding="utf-8")

    assert "{MICROSIM_AS_OF_LINE}" in page_src
    assert "{currentLawAsOfLine(YEAR)}" in page_src
    assert "{MICROSIM_AS_OF_LINE}" in methodology_src
