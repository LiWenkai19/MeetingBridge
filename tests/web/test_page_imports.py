"""Static layering checks for Streamlit pages."""

from __future__ import annotations

import ast
from pathlib import Path


def test_pages_only_import_web_services_and_streamlit() -> None:
    pages_dir = Path(__file__).resolve().parents[2] / "apps" / "web" / "pages"
    stdlib_allowed = {"__future__", "datetime", "pathlib", "queue", "threading"}
    violations: list[str] = []
    for path in pages_dir.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                allowed = (
                    name == "streamlit"
                    or name == "apps.web.services"
                    or name.split(".", 1)[0] in stdlib_allowed
                )
                if not allowed:
                    violations.append(f"{path.name}:{node.lineno}:{name}")
    assert violations == []