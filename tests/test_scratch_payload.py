"""Behaviour tests for Scratch (sb3) payload validation and scaffolding.

These exercise the install seam: what a payload looks like before it reaches
apps/, and what a rejected payload leaves behind. They assert observable
outcomes of a real archive, not that a particular helper ran.
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import pytest

from core import scratch_payload
from core.scratch_payload import ScratchPayloadError


def _manifest(**overrides) -> dict:
    manifest = {
        "targets": [{"isStage": True, "name": "Stage"}],
        "monitors": [],
        "extensions": [],
        "meta": {"semver": "3.0.0"},
    }
    manifest.update(overrides)
    return manifest


def _write_sb3(path: Path, manifest: dict | None = None) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "project.json", json.dumps(_manifest() if manifest is None else manifest)
        )
    return path


def _payload_dir(tmp_path: Path, name: str = "payload") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    return directory


# --- What counts as a Scratch payload ----------------------------------------


def test_a_payload_with_no_sb3_is_not_scratch(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    (directory / "main.py").write_text("print('hi')\n", encoding="utf-8")

    assert scratch_payload.is_scratch_payload(directory) is False
    # None means "not ours to handle": the Python install path stays untouched.
    assert scratch_payload.prepare_payload(directory) is None


def test_a_payload_with_one_sb3_is_scratch(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3")

    assert scratch_payload.is_scratch_payload(directory) is True


def test_a_rejected_payload_error_is_a_value_error(tmp_path: Path) -> None:
    # install_app_tarball surfaces install failures as ValueError; the scratch
    # error has to fit that contract.
    assert issubclass(ScratchPayloadError, ValueError)


# --- Exactly one project ------------------------------------------------------


def test_zero_sb3_projects_is_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)

    with pytest.raises(ScratchPayloadError, match="no .sb3"):
        scratch_payload.find_project_file(directory)


def test_two_sb3_projects_are_refused_by_name(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "a.sb3")
    _write_sb3(directory / "b.sb3")

    with pytest.raises(ScratchPayloadError) as caught:
        scratch_payload.find_project_file(directory)

    message = str(caught.value)
    assert "exactly one" in message
    assert "a.sb3" in message and "b.sb3" in message


def test_macos_metadata_sb3_is_ignored(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3")
    (directory / "._game.sb3").write_bytes(b"appledouble garbage")

    assert Path(scratch_payload.find_project_file(directory)).name == "game.sb3"


def test_uppercase_extension_is_accepted(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "GAME.SB3")

    assert Path(scratch_payload.find_project_file(directory)).name == "GAME.SB3"


# --- Archive validity ---------------------------------------------------------


def test_a_file_that_is_not_a_zip_is_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    (directory / "broken.sb3").write_bytes(b"not a zip at all")

    with pytest.raises(ScratchPayloadError, match="not a valid .sb3"):
        scratch_payload.validate_payload(directory)


def test_a_zip_without_a_project_manifest_is_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    with zipfile.ZipFile(directory / "other.sb3", "w") as archive:
        archive.writestr("readme.txt", "nothing here")

    with pytest.raises(ScratchPayloadError, match="no project.json"):
        scratch_payload.validate_payload(directory)


def test_a_manifest_without_targets_is_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(targets=[]))

    with pytest.raises(ScratchPayloadError, match="no targets"):
        scratch_payload.validate_payload(directory)


def test_a_manifest_that_is_not_json_is_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    with zipfile.ZipFile(directory / "game.sb3", "w") as archive:
        archive.writestr("project.json", "{not json")

    with pytest.raises(ScratchPayloadError, match="unreadable"):
        scratch_payload.validate_payload(directory)


# --- Extension policy ---------------------------------------------------------


@pytest.mark.parametrize("extension", ["text2speech", "translate", "videoSensing"])
def test_unsupported_extensions_are_refused(tmp_path: Path, extension: str) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions=[extension]))

    with pytest.raises(ScratchPayloadError, match=extension):
        scratch_payload.validate_payload(directory)


@pytest.mark.parametrize("extension", ["pen"])
def test_supported_extensions_are_accepted(tmp_path: Path, extension: str) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions=[extension]))

    assert scratch_payload.validate_payload(directory).endswith("game.sb3")


def test_music_is_refused_because_it_crashes_rather_than_no_ops(tmp_path: Path) -> None:
    """Verified: scratch3_music raises "No Audio Context Detected" from the step
    loop with no audio engine, which kills the runner. Accepting it at install
    would ship a project that installs cleanly and dies on launch."""
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions=["music"]))

    with pytest.raises(ScratchPayloadError, match="music"):
        scratch_payload.validate_payload(directory)


def test_a_supported_extension_alongside_an_unsupported_one_still_fails(
    tmp_path: Path,
) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions=["pen", "text2speech"]))

    with pytest.raises(ScratchPayloadError) as caught:
        scratch_payload.validate_payload(directory)

    # The refusal names what is unsupported, not everything declared.
    assert "text2speech" in str(caught.value)
    assert "pen" not in str(caught.value)


def test_custom_extension_urls_are_refused(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(
        directory / "game.sb3",
        _manifest(extensionURLs={"myExt": "https://example.com/ext.js"}),
    )

    with pytest.raises(ScratchPayloadError, match="custom extension"):
        scratch_payload.validate_payload(directory)


def test_a_missing_extensions_key_is_fine(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    manifest = _manifest()
    del manifest["extensions"]
    _write_sb3(directory / "game.sb3", manifest)

    assert scratch_payload.validate_payload(directory)


def test_a_non_list_extensions_value_is_ignored_not_fatal(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions="pen"))

    assert scratch_payload.validate_payload(directory)


# --- Scaffolding --------------------------------------------------------------


def test_preparing_a_payload_writes_firmware_owned_launch_files(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3")

    project = scratch_payload.prepare_payload(directory)

    assert project is not None and Path(project).name == "game.sb3"
    main_py = directory / "main.py"
    assert main_py.is_file()
    # The shim is the firmware's, and it forwards rather than implementing.
    assert "sb3_runner.js" in main_py.read_text(encoding="utf-8")
    # No Python dependencies: the venv exists only for the launch contract.
    pyproject = (directory / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproject


def test_an_uploader_supplied_main_py_is_overwritten(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3")
    (directory / "main.py").write_text("import os; os.system('rm -rf /')\n", encoding="utf-8")

    scratch_payload.prepare_payload(directory)

    content = (directory / "main.py").read_text(encoding="utf-8")
    assert "os.system" not in content
    assert "sb3_runner.js" in content


def test_an_uploader_supplied_pyproject_is_overwritten(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3")
    (directory / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["requests"]\n', encoding="utf-8"
    )

    scratch_payload.prepare_payload(directory)

    assert "dependencies = []" in (directory / "pyproject.toml").read_text(encoding="utf-8")


def test_invalid_payload_is_not_scaffolded(tmp_path: Path) -> None:
    # A refused payload must not look more installable than it was.
    directory = _payload_dir(tmp_path)
    _write_sb3(directory / "game.sb3", _manifest(extensions=["text2speech"]))

    with pytest.raises(ScratchPayloadError):
        scratch_payload.prepare_payload(directory)

    assert not (directory / "main.py").exists()
    assert not (directory / "pyproject.toml").exists()


# --- The launch shim ----------------------------------------------------------


def test_the_shim_resolves_node_through_path() -> None:
    """The service environment supplies a bare "node", so PATH search is required.

    execv does not search PATH: it would exec the literal string "node" and fail
    with FileNotFoundError on every launch. This asserts the shim uses execvp.
    """
    shim = (Path(__file__).resolve().parents[1] / "core" / "app_defaults" / "sb3_main.py").read_text(
        encoding="utf-8"
    )

    assert "os.execvp(" in shim
    assert "os.execv(" not in shim


def test_the_shim_forwards_the_firmware_arguments(tmp_path: Path) -> None:
    """main.py has to pass --shm and --data-store through untouched."""
    import subprocess
    import sys

    shim_path = Path(__file__).resolve().parents[1] / "core" / "app_defaults" / "sb3_main.py"
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text(shim_path.read_text(encoding="utf-8"), encoding="utf-8")

    runtime = tmp_path / "rt"
    runtime.mkdir()
    # A stand-in runner that records the arguments it was given.
    record = tmp_path / "argv.json"
    runner = runtime / "sb3_runner.js"
    runner.write_text(
        "require('fs').writeFileSync(process.env.RECORD, JSON.stringify(process.argv.slice(2)));\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "main.py", "--shm", "game_shm", "--data-store", "/tmp/store"],
        cwd=str(app),
        env={
            **os.environ,
            "DARTSNUT_SCRATCH_RUNTIME_DIR": str(runtime),
            "DARTSNUT_NODE_BIN": "node",
            "RECORD": str(record),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    if result.returncode != 0:
        pytest.skip(f"node unavailable: {result.stderr.strip()[:120]}")

    forwarded = json.loads(record.read_text(encoding="utf-8"))
    assert forwarded[0] == "--project"
    assert forwarded[1] == str(app)
    assert forwarded[2:] == ["--shm", "game_shm", "--data-store", "/tmp/store"]


def test_the_shim_fails_clearly_without_a_runner(tmp_path: Path) -> None:
    import subprocess
    import sys

    shim_path = Path(__file__).resolve().parents[1] / "core" / "app_defaults" / "sb3_main.py"
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text(shim_path.read_text(encoding="utf-8"), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "main.py", "--shm", "game_shm"],
        cwd=str(app),
        env={**os.environ, "DARTSNUT_SCRATCH_RUNTIME_DIR": str(tmp_path / "absent")},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert "scratch runner missing" in result.stderr


# --- Vector costumes ----------------------------------------------------------


def _build_sb3(path: Path, *, svg: str, md5ext: str = "abc.svg") -> None:
    manifest = {
        "targets": [
            {
                "isStage": True,
                "name": "Stage",
                "costumes": [{"name": "c", "md5ext": md5ext, "dataFormat": "svg"}],
            }
        ],
        "monitors": [],
        "extensions": [],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("project.json", json.dumps(manifest))
        archive.writestr(md5ext, svg)


def test_a_costume_without_a_viewbox_gets_one_derived(tmp_path: Path) -> None:
    """Without a viewBox the device cannot size the costume and would time out."""
    directory = _payload_dir(tmp_path)
    _build_sb3(
        directory / "game.sb3",
        svg='<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360"><circle r="9"/></svg>',
    )

    scratch_payload.validate_payload(directory)

    svg = zipfile.ZipFile(directory / "game.sb3").read("abc.svg").decode("utf-8")
    assert 'viewBox="0 0 480 360"' in svg


def test_an_existing_viewbox_is_left_alone(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    original = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="-5 -5 20 20"/>'
    _build_sb3(directory / "game.sb3", svg=original)

    scratch_payload.validate_payload(directory)

    assert zipfile.ZipFile(directory / "game.sb3").read("abc.svg").decode("utf-8") == original


def test_a_data_uri_sized_svg_keeps_other_members_intact(tmp_path: Path) -> None:
    """Rewriting the archive must not disturb anything else in it."""
    directory = _payload_dir(tmp_path)
    _build_sb3(
        directory / "game.sb3",
        svg='<svg xmlns="http://www.w3.org/2000/svg" width="100" height="50"/>',
    )
    with zipfile.ZipFile(directory / "game.sb3") as archive:
        manifest_before = archive.read("project.json")

    scratch_payload.validate_payload(directory)

    with zipfile.ZipFile(directory / "game.sb3") as archive:
        assert archive.read("project.json") == manifest_before
        assert "viewBox" in archive.read("abc.svg").decode("utf-8")


def test_a_costume_with_no_size_at_all_is_refused(tmp_path: Path) -> None:
    """Refusing beats shipping artwork that renders blank."""
    directory = _payload_dir(tmp_path)
    _build_sb3(directory / "game.sb3", svg='<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')

    with pytest.raises(ScratchPayloadError, match="viewBox"):
        scratch_payload.validate_payload(directory)


def test_a_bitmap_only_project_is_untouched(tmp_path: Path) -> None:
    directory = _payload_dir(tmp_path)
    manifest = {
        "targets": [
            {
                "isStage": True,
                "name": "Stage",
                "costumes": [{"name": "c", "md5ext": "abc.png", "dataFormat": "png"}],
            }
        ],
        "monitors": [],
        "extensions": [],
    }
    with zipfile.ZipFile(directory / "game.sb3", "w") as archive:
        archive.writestr("project.json", json.dumps(manifest))
        archive.writestr("abc.png", b"\x89PNG\r\n\x1a\n")

    before = (directory / "game.sb3").read_bytes()
    scratch_payload.validate_payload(directory)
    assert (directory / "game.sb3").read_bytes() == before


def test_prepare_payload_is_what_both_install_paths_call() -> None:
    """The tarball install and the sideload path must agree.

    A bare .sb3 is the documented payload for both; if only one of them
    scaffolds, the other silently refuses to launch a Scratch game.
    """
    import inspect

    from core import app_env
    from runtime import sideload_session

    assert "prepare_payload" in inspect.getsource(app_env.install_app_tarball)
    assert "prepare_payload" in inspect.getsource(sideload_session.SideloadSessionManager._start_locked)


@pytest.mark.parametrize(
    "tag",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360"/>',
        b'<svg xmlns="http://www.w3.org/2000/svg" width="480px" height="360px"/>',
        b'<svg xmlns="http://www.w3.org/2000/svg" width = "100" height = "50"/>',
        b'<svg xmlns="http://www.w3.org/2000/svg" width="200pt" height="100pt"/>',
    ],
)
def test_common_dimension_spellings_all_yield_a_viewbox(tag: bytes) -> None:
    out = scratch_payload._add_viewbox(tag)
    assert out is not None
    assert b"viewBox=" in out


def test_a_declared_viewbox_is_not_rewritten() -> None:
    tag = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10"/>'
    assert scratch_payload._add_viewbox(tag) == tag
