"""The dependency rule from the design: imports only point down the layer stack."""
import shutil
import subprocess

import pytest


def test_import_contracts(root):
    exe = shutil.which("lint-imports")
    if exe is None:
        pytest.skip("import-linter not installed")
    r = subprocess.run([exe], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
