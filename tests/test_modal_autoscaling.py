"""The Modal web endpoint must scale to zero when idle.

A minimum of one container bills around the clock, even without requests.
An idle container can stay up for ``scaledown_window`` seconds after its last
request so nearby requests can reuse it. A request after scale-down incurs a
cold start.
These tests check the ``web`` decorator in ``modal_app.py`` as source.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _web_function_kwargs(source: str) -> dict[str, ast.expr]:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "web":
            continue
        for decorator in node.decorator_list:
            if not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "function"
            ):
                continue
            kwargs = {}
            for keyword in decorator.keywords:
                name = keyword.arg
                assert name is not None, (
                    "The autoscaling guard cannot read unpacked keyword "
                    "arguments on `web`. Use explicit keyword arguments."
                )
                kwargs[name] = keyword.value
                if name not in {"min_containers", "scaledown_window"}:
                    continue
                try:
                    ast.literal_eval(keyword.value)
                except ValueError as error:
                    raise AssertionError(
                        f"Use a literal for `{name}` on `web` so the autoscaling guard can read it."
                    ) from error
            return kwargs
    raise AssertionError("no @app.function(...) decorator on `web` in modal_app.py")


def test_web_endpoint_scales_to_zero() -> None:
    kwargs = _web_function_kwargs((ROOT / "modal_app.py").read_text())
    assert "keep_warm" not in kwargs, "`keep_warm` pins warm containers. Use min_containers=0."
    min_containers = ast.literal_eval(kwargs.get("min_containers", ast.Constant(0)))
    assert min_containers == 0, (
        f"modal_app.py sets min_containers={min_containers} on `web`. A minimum "
        "of one container bills around the clock, even without requests. "
        "Use min_containers=0."
    )


def test_web_endpoint_has_a_bounded_idle_window() -> None:
    kwargs = _web_function_kwargs((ROOT / "modal_app.py").read_text())
    assert "scaledown_window" in kwargs, (
        "Set scaledown_window on `web` so nearby requests can reuse a running container."
    )
    window = ast.literal_eval(kwargs["scaledown_window"])
    assert 60 <= window <= 1200, (
        f"scaledown_window={window}s. Keep it between 1 and 20 minutes to allow "
        "nearby requests to reuse a running container and bound idle time."
    )


def test_web_function_kwargs_rejects_unpacked_keywords() -> None:
    source = """
@app.function(**{"min_containers": 1}, scaledown_window=900)
def web():
    pass
"""
    with pytest.raises(AssertionError, match="cannot read unpacked keyword arguments"):
        _web_function_kwargs(source)


@pytest.mark.parametrize("name", ["min_containers", "scaledown_window"])
def test_web_function_kwargs_rejects_nonliteral_scaling_values(name: str) -> None:
    source = f"@app.function({name}=CONFIGURED_VALUE)\ndef web():\n    pass\n"
    with pytest.raises(AssertionError, match=f"Use a literal for `{name}`"):
        _web_function_kwargs(source)
