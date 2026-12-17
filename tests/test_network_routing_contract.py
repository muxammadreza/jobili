from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).parents[1] / "src" / "jobili"
RAW_CLIENT_ALLOWLIST = {
    SRC / "transport" / "http.py",
    SRC / "transport" / "curl.py",
    SRC / "egress" / "qualification.py",
    SRC / "egress" / "probe.py",
}


def _calls(path: Path) -> list[ast.Call]:
    return [node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call)]


def _call_name(call: ast.Call) -> str:
    parts: list[str] = []
    node: ast.AST = call.func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def test_production_network_code_has_no_direct_bypass_surface() -> None:
    failures: list[str] = []
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        rel = path.relative_to(SRC)
        if "RouteSelectionPolicy" in text:
            failures.append(f"{rel}: legacy RouteSelectionPolicy")
        if "allow_direct=True" in text or "allow_direct = True" in text:
            failures.append(f"{rel}: allow_direct=True")
        if "policy=None" in text or "policy = None" in text:
            failures.append(f"{rel}: policy=None")
        for call in _calls(path):
            name = _call_name(call)
            if path not in RAW_CLIENT_ALLOWLIST and name.endswith(("httpx.AsyncClient", "AsyncSession")):
                failures.append(f"{rel}:{call.lineno}: raw client {name}")
            if rel.parts[:2] == ("providers", "eluta") and name.endswith("AsyncSession"):
                failures.append(f"{rel}:{call.lineno}: raw curl session in provider")
    assert failures == []


def test_browseroxide_runtime_navigation_requires_route_parameter() -> None:
    path = SRC / "browser" / "client.py"
    tree = ast.parse(path.read_text())
    methods = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"navigate_response", "fetch_text", "_navigate_once", "_navigate_cold_sync"}
    }
    for name in ("navigate_response", "fetch_text", "_navigate_once", "_navigate_cold_sync"):
        node = methods[name]
        args = [*node.args.args, *node.args.kwonlyargs]
        route = next(arg for arg in args if arg.arg == "route")
        annotation = ast.unparse(route.annotation) if route.annotation is not None else ""
        assert "None" not in annotation, (name, annotation)


def test_provider_browser_calls_always_supply_route_keyword() -> None:
    failures: list[str] = []
    for path in (SRC / "providers").rglob("*.py"):
        for call in _calls(path):
            name = _call_name(call)
            if name.endswith(("navigate_response", "fetch_text")):
                keyword_names = {keyword.arg for keyword in call.keywords}
                if "route" not in keyword_names:
                    failures.append(f"{path.relative_to(SRC)}:{call.lineno}:{name}")
    assert failures == []
