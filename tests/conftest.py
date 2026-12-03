import os
from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption("--scratch-wheel", help="Test offline with this Scratch engine wheel and adjacent dependency wheels")


@pytest.fixture
def scratch_wheel(request, tmp_path):
    path = request.config.getoption("--scratch-wheel") or os.environ.get("DARTSNUT_TEST_SCRATCH_WHEEL")
    if not path:
        pytest.skip("pass --scratch-wheel with its dependency wheels in the same directory")
    wheel = Path(path).resolve()
    if not wheel.is_file() or wheel.suffix != ".whl":
        pytest.fail(f"Scratch engine wheel is missing or invalid: {wheel}")
    import zipfile
    with zipfile.ZipFile(wheel) as archive:
        metadata = next(archive.read(name).decode("utf-8") for name in archive.namelist() if name.endswith("/METADATA"))
    fields = dict(line.split(": ", 1) for line in metadata.splitlines() if ": " in line)
    if fields.get("Name") != "pydartsnut-scratch" or fields.get("Version") != "0.4.0":
        pytest.fail(f"Scratch wheel is not pydartsnut-scratch 0.4.0: {wheel.name}")
    wheelhouse = tmp_path / "scratch-wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / wheel.name).symlink_to(wheel)
    for dependency in wheel.parent.glob("*.whl"):
        if not dependency.name.startswith("pydartsnut_scratch-"):
            (wheelhouse / dependency.name).symlink_to(dependency)
    request.getfixturevalue("monkeypatch").setenv("UV_NO_INDEX", "1")
    request.getfixturevalue("monkeypatch").setenv("UV_FIND_LINKS", str(wheelhouse))
    return wheelhouse
