"""The Mac runner's Python (#1053): macrunner/install.sh makes its venv with /usr/bin/python3, which is 3.9 there.

Python 3.9 parses `zip(..., strict=...)` and stops on it only when the line runs, so the secret scan of every Merge and
Push failed there while each newer Python passed. These tests read the files that the Server ships to the Mac."""
from __future__ import annotations

import ast
import io
import tarfile

from harness_modules.runners import mac_client


def shipped() -> dict[str, str]:
    """Name and text of each Python file in the bundle that the Server ships."""
    with tarfile.open(fileobj=io.BytesIO(mac_client.package_bytes())) as tar:
        return {member.name: tar.extractfile(member).read().decode("utf-8")
                for member in tar.getmembers() if member.name.endswith(".py")}


def test_shipped_files_parse_as_python_3_9():
    files = shipped()
    assert {"app/harness_runner.py", "app/harness/projects.py", "app/harness/changes.py"} <= set(files)
    for name, text in files.items():
        ast.parse(text, name, feature_version=(3, 9))


def test_shipped_files_give_zip_no_keyword():
    found = [f"{name}:{node.lineno}" for name, text in shipped().items() for node in ast.walk(ast.parse(text))
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "zip"
             and node.keywords]
    assert found == []      # `strict` came with Python 3.10
