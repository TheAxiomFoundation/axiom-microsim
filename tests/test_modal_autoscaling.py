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
    web_functions = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "web"
    ]
    assert len(web_functions) == 1, "Expected exactly one module-level `def web` in modal_app.py"

    function_decorators = [
        decorator
        for decorator in web_functions[0].decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "function"
    ]
    decorator_error = "Expected exactly one @app.function(...) decorator on `web`"
    assert len(function_decorators) == 1, decorator_error
    decorator = function_decorators[0]
    receiver = decorator.func.value
    assert isinstance(receiver, ast.Name) and receiver.id == "app", decorator_error

    kwargs = {}
    for keyword in decorator.keywords:
        name = keyword.arg
        assert name is not None, (
            "The autoscaling guard cannot read unpacked keyword "
            "arguments on `web`. Use explicit keyword arguments."
        )
        value = keyword.value
        kwargs[name] = value
        if name not in {"min_containers", "scaledown_window"}:
            continue
        assert isinstance(value, ast.Constant) and type(value.value) is int, (
            f"Use a literal for `{name}` on `web` so the autoscaling guard can read it. "
            "The value must be an integer."
        )
    return kwargs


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


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            """
@app.function(min_containers=0, scaledown_window=900)
def web():
    pass

@app.function(min_containers=1, scaledown_window=900)
def web():
    pass
""",
            id="duplicate",
        ),
        pytest.param(
            """
def outer():
    @app.function(min_containers=0, scaledown_window=900)
    def web():
        pass
""",
            id="nested-only",
        ),
    ],
)
def test_web_function_kwargs_rejects_invalid_web_definitions(source: str) -> None:
    with pytest.raises(AssertionError, match="exactly one module-level `def web`"):
        _web_function_kwargs(source)


def test_web_function_kwargs_rejects_stacked_other_function() -> None:
    source = """
class Other:
    def function(self, **kwargs):
        def identity(function):
            return function
        return identity

other = Other()

@other.function(min_containers=0, scaledown_window=900)
@app.function(min_containers=1, scaledown_window=900)
@modal.asgi_app()
def web():
    pass
"""
    with pytest.raises(AssertionError, match=r"exactly one @app\.function"):
        _web_function_kwargs(source)


@pytest.mark.parametrize(
    "decorators",
    [
        pytest.param(
            "@app.function(min_containers=0, scaledown_window=900)\n"
            "@app.function(min_containers=1, scaledown_window=900)",
            id="duplicate-app-function",
        ),
        pytest.param("@other.function(min_containers=0)", id="wrong-name"),
        pytest.param("@namespace.app.function(min_containers=0)", id="qualified-app"),
    ],
)
def test_web_function_kwargs_rejects_invalid_function_decorators(decorators: str) -> None:
    source = f"{decorators}\ndef web():\n    pass\n"
    with pytest.raises(AssertionError, match=r"exactly one @app\.function"):
        _web_function_kwargs(source)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("min_containers", "0.0", id="float-floor"),
        pytest.param("scaledown_window", "900.5", id="float-window"),
        pytest.param("min_containers", "False", id="bool-floor"),
        pytest.param("min_containers", '"0"', id="string-floor"),
        pytest.param("scaledown_window", '"900"', id="string-window"),
    ],
)
def test_web_function_kwargs_rejects_noninteger_scaling_values(name: str, value: str) -> None:
    source = f"@app.function({name}={value})\ndef web():\n    pass\n"
    with pytest.raises(AssertionError, match=f"Use a literal for `{name}`.*must be an integer"):
        _web_function_kwargs(source)
