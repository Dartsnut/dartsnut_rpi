"""Third-party Scratch archives cross the firmware boundary without conversion."""

import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from core.app_env import install_app_tarball
from core.scratch_payload import ScratchPayloadError, validate_payload
from runtime.sideload_session import SideloadError, SideloadSessionManager


BUILT_INS = ["music", "text2speech", "translate", "videoSensing"]
BLOCKS = {
    "flag": {"opcode": "event_whenflagclicked", "next": "drum", "topLevel": True},
    "drum": {"opcode": "music_playDrumForBeats", "next": "speak"},
    "speak": {"opcode": "text2speech_speakAndWait", "next": "say"},
    "say": {"opcode": "looks_say", "inputs": {"MESSAGE": [2, "translate"]}, "next": "video"},
    "translate": {"opcode": "translate_getTranslate", "parent": "say"},
    "video": {"opcode": "videoSensing_videoToggle", "next": "show"},
    "show": {"opcode": "looks_show"},
}
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="30" height="24"><g transform="translate(2 1)"><rect width="24" height="20" fill="red"/></g></svg>'


def _project(*, svg=SVG, **changes):
    stage = {"isStage": True, "name": "Stage"}
    sprite = {
        "name": "Trace", "visible": False, "blocks": BLOCKS,
        "costumes": [{"md5ext": "red.svg", "rotationCenterX": 15, "rotationCenterY": 12}],
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as sb3:
        sb3.writestr("project.json", json.dumps({"targets": [stage, sprite], **changes}))
        sb3.writestr("red.svg", svg)
    return archive.getvalue()


def _tarball(path, project):
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("upload/Project.sb3")
        member.size = len(project)
        archive.addfile(member, io.BytesIO(project))
    return path


def test_install_preserves_dimensioned_svg_and_unsupported_scripts(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    source = _project(extensions=[*BUILT_INS, "pen"])
    upload = _tarball(tmp_path / "upload.tar.gz", source)

    installed = Path(install_app_tarball(upload, "scratch")) / "Project.sb3"

    assert installed.read_bytes() == source
    assert any(all(extension in record.message for extension in BUILT_INS) for record in caplog.records)


@pytest.mark.parametrize(("project", "reason"), [
    (b"not a ZIP", "not a valid .sb3"),
    (_project(targets=[{"name": "sprite"}]), "no stage target"),
    (_project(targets=[{"isStage": True}, {"isStage": "false"}]), "invalid target"),
    (_project(targets=[{"isStage": True, "blocks": {"a": {"opcode": []}}}]), "invalid block"),
    (_project(extensions={"music": True}), "invalid extensions"),
    (_project(extensions=BUILT_INS, extensionURLs={"music": "https://example.invalid/music.js"}), "custom extension"),
    (_project(extensionURLs=["https://example.invalid/music.js"]), "invalid extensionURLs"),
    (_project(targets=[{"isStage": True, "costumes": [{"md5ext": "missing.svg"}]}]), "costume.*missing"),
    (_project(targets=[{"isStage": True, "sounds": [{"assetId": "missing", "dataFormat": "wav"}]}]), "sound.*missing"),
    (_project(targets=[{"isStage": True, "costumes": [{"md5ext": "../red.svg"}]}]), "unsafe costume"),
    (_project(targets=[{"isStage": True, "costumes": [{"md5ext": "https://example.invalid/red.svg"}]}]), "unsafe costume"),
    (_project(targets=[{"isStage": True, "sounds": [{"md5ext": r"C:\temp\sound.wav"}]}]), "unsafe sound"),
])
def test_refused_upload_does_not_replace_a_working_install(tmp_path, monkeypatch, project, reason):
    monkeypatch.chdir(tmp_path)
    known_good = _project(svg=SVG.replace(b'height="24"', b'height="24" viewBox="0 0 30 24"', 1))
    upload = tmp_path / "upload.tar.gz"
    installed = Path(install_app_tarball(_tarball(upload, known_good), "scratch")) / "Project.sb3"

    with pytest.raises(ValueError, match=reason):
        install_app_tarball(_tarball(upload, project), "scratch")

    assert installed.read_bytes() == known_good


def test_project_symlink_cannot_read_outside_payload(tmp_path):
    project = tmp_path / "outside.sb3"
    project.write_bytes(_project())
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "Project.sb3").symlink_to(project)

    with pytest.raises(ScratchPayloadError, match="symbolic link"):
        validate_payload(payload)


def test_corrupt_archive_member_is_refused(tmp_path):
    (tmp_path / "Project.sb3").write_bytes(_project().replace(SVG, b" " * len(SVG), 1))
    with pytest.raises(ScratchPayloadError, match="red.svg"):
        validate_payload(tmp_path)


def test_sideload_refuses_external_extension_before_starting(tmp_path):
    manager = SideloadSessionManager(apps_dir=str(tmp_path), start_watchdog=False)
    manager.upload_file("session", "scratch", "Project.sb3", _project(
        extensions=BUILT_INS,
        extensionURLs={"translate": "https://example.invalid/extension.js"},
    ))

    with pytest.raises(SideloadError, match="custom extension"):
        manager.start(session_id="session", app_id="scratch", size=[64, 32])

    assert not (tmp_path / ".sideload" / "session" / "scratch" / "main.py").exists()
