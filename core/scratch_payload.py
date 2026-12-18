"""Validation and scaffolding for Scratch 3 (.sb3) app payloads.

Pure file work over a staged payload directory: no devices, no network, no
runtime. That keeps it usable from the install path in ``core`` without
inverting the layering rule that ``runtime`` may import ``core`` but never the
reverse.

- A payload carries exactly one ``.sb3`` at its root, plus nothing else that
  matters. Zero or several is a hard failure, so an ambiguous payload is refused
  rather than resolved by directory order.
- The archive must open and contain a parseable ``project.json`` with targets.
- Required costumes and sounds must be members of the archive.
- Unsupported built-in extensions are kept for the author; the engine skips
  their blocks. Custom extension URLs are refused and never fetched.
- The archive is never rewritten. SVG bounds are a rendering concern.

The firmware, not the uploader, writes ``main.py`` and ``pyproject.toml``. That
is what makes a payload just a Scratch project, and it removes the channel a
user-supplied ``main.py`` would otherwise open.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import zipfile
import zlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

_log = logging.getLogger(__name__)

DEFAULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_defaults")
ENGINE_SHIM = "scratch_main.py"
ENGINE_PYPROJECT = "scratch_pyproject.toml"
PROJECT_MANIFEST = "project.json"

# Built-in extension IDs declared by Scratch 3 project manifests.
UNSUPPORTED_EXTENSIONS = frozenset({
    "text2speech",
    "translate",
    "videoSensing",
    "music",
})


class ScratchPayloadError(ValueError):
    """A payload is not a runnable Scratch project. Raised at install time."""


def _sb3_entries(directory: str) -> list[str]:
    try:
        return sorted(
            name for name in os.listdir(directory)
            if name.lower().endswith(".sb3") and not name.startswith("._")
        )
    except OSError as e:
        raise ScratchPayloadError(f"cannot read payload directory: {e}") from e


def is_scratch_payload(directory: str) -> bool:
    """True when a staged payload contains a Scratch project at all.

    A Python game payload has no .sb3 and must keep flowing through the existing
    install path untouched.
    """
    try:
        return any(
            name.lower().endswith(".sb3")
            for name in os.listdir(directory)
            if not name.startswith("._")
        )
    except OSError:
        return False


def find_project_file(directory: str) -> str:
    """Return the single .sb3 at ``directory``'s root."""
    entries = _sb3_entries(directory)
    if not entries:
        raise ScratchPayloadError("payload contains no .sb3 project")
    if len(entries) > 1:
        raise ScratchPayloadError(
            f"payload contains {len(entries)} .sb3 projects, expected exactly one: "
            + ", ".join(entries)
        )
    path = os.path.join(directory, entries[0])
    if os.path.islink(path):
        raise ScratchPayloadError("a .sb3 project cannot be a symbolic link")
    return path


def _read_project_manifest(archive: zipfile.ZipFile, name: str) -> dict[str, Any]:
    try:
        raw = archive.read(PROJECT_MANIFEST)
    except KeyError as e:
        raise ScratchPayloadError(f"{name} has no {PROJECT_MANIFEST}") from e
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ScratchPayloadError(f"{name} has an unreadable {PROJECT_MANIFEST}: {e}") from e
    if not isinstance(manifest, dict):
        raise ScratchPayloadError(f"{name} manifest is not an object")
    if not isinstance(manifest.get("targets"), list) or not manifest["targets"]:
        raise ScratchPayloadError(f"{name} manifest has no targets")
    targets = manifest["targets"]
    if not all(isinstance(target, dict) and isinstance(target.get("isStage", False), bool) for target in targets):
        raise ScratchPayloadError(f"{name} manifest contains an invalid target")
    stages = sum(target.get("isStage") is True for target in targets)
    if not stages:
        raise ScratchPayloadError(f"{name} manifest has no stage target")
    if stages > 1:
        raise ScratchPayloadError(f"{name} manifest has more than one stage target")
    return manifest


def _validate_blocks(target: dict[str, Any]) -> None:
    blocks = target.get("blocks", {})
    if not isinstance(blocks, dict):
        raise ScratchPayloadError("invalid blocks: expected an object")
    for block_id, block in blocks.items():
        # Scratch serializes standalone variable and list reporters as arrays.
        if isinstance(block, list) and len(block) >= 3 and block[0] in (12, 13):
            continue
        if (
            not isinstance(block, dict)
            or not isinstance(block.get("opcode"), str)
            or not block["opcode"]
            or (block.get("next") is not None and not isinstance(block["next"], str))
            or any(key in block and not isinstance(block[key], dict) for key in ("fields", "inputs"))
        ):
            raise ScratchPayloadError(f"invalid block {block_id!r}")


def _validate_assets(target: dict[str, Any], members: set[str], svgs: set[str]) -> None:
    for kind in ("costume", "sound"):
        assets = target.get(kind + "s", [])
        if not isinstance(assets, list):
            raise ScratchPayloadError(f"invalid {kind}s: expected a list")
        for entry in assets:
            if not isinstance(entry, dict):
                raise ScratchPayloadError(f"invalid {kind} entry")
            name = entry.get("md5ext")
            asset_id, data_format = entry.get("assetId"), entry.get("dataFormat")
            if name in (None, "") and all(isinstance(part, str) and part for part in (asset_id, data_format)):
                name = f"{asset_id}.{data_format}"
            if name is not None and (
                not isinstance(name, str) or name in (".", "..") or any(c in name for c in "/\\:\0")
            ):
                raise ScratchPayloadError(f"unsafe {kind} asset reference: {name!r}")
            if not name or name == PROJECT_MANIFEST or name not in members:
                raise ScratchPayloadError(f"{kind} asset is missing from the project archive: {name!r}")
            if kind == "costume" and name.lower().endswith(".svg"):
                svgs.add(name)


def _validate_project(sb3_path: str) -> None:
    name = os.path.basename(sb3_path)
    try:
        with zipfile.ZipFile(sb3_path) as archive:
            manifest = _read_project_manifest(archive, name)
            extensions = manifest.get("extensions", [])
            if not isinstance(extensions, list) or not all(isinstance(ext, str) and ext for ext in extensions):
                raise ScratchPayloadError("invalid extensions: expected a list of IDs")
            urls = manifest.get("extensionURLs", {})
            if not isinstance(urls, dict):
                raise ScratchPayloadError("invalid extensionURLs: expected an object")
            if urls:
                raise ScratchPayloadError("project loads custom extensions; external extensions are not allowed")

            names = archive.namelist()
            members = set(names)
            if len(members) != len(names):
                raise ScratchPayloadError(f"{name} has duplicate archive members")
            svgs: set[str] = set()
            for target in manifest["targets"]:
                _validate_blocks(target)
                _validate_assets(target, members, svgs)

            corrupt = archive.testzip()
            if corrupt is not None:
                raise ScratchPayloadError(f"{name} has a corrupt archive member: {corrupt!r}")
            for member in sorted(svgs):
                try:
                    root = ElementTree.fromstring(archive.read(member))
                except (ElementTree.ParseError, LookupError) as error:
                    raise ScratchPayloadError(f"{member!r} is not valid SVG: {error}") from error
                if root.tag not in ("svg", "{http://www.w3.org/2000/svg}svg"):
                    raise ScratchPayloadError(f"{member!r} is not valid SVG: expected an svg root")
    except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error) as e:
        raise ScratchPayloadError(f"{name} is not a valid .sb3: {e}") from e

    skipped = UNSUPPORTED_EXTENSIONS.intersection(extensions)
    if skipped:
        _log.warning("scratch payload: unsupported built-in extensions will be skipped: %s", ", ".join(sorted(skipped)))


def validate_payload(directory: str) -> str:
    """Validate a staged payload without changing it; return its project file path."""
    sb3_path = find_project_file(directory)
    _validate_project(sb3_path)
    return sb3_path


def _scaffold_payload(directory: str) -> None:
    """Write the firmware-owned main.py and pyproject.toml into a payload.

    Overwrites unconditionally: these files belong to the firmware, and a payload
    that shipped its own must not be able to keep it.
    """
    shim_src = os.path.join(DEFAULTS_DIR, ENGINE_SHIM)
    pyproject_src = os.path.join(DEFAULTS_DIR, ENGINE_PYPROJECT)
    try:
        shutil.copy2(shim_src, os.path.join(directory, "main.py"))
        shutil.copy2(pyproject_src, os.path.join(directory, "pyproject.toml"))
    except OSError as e:
        raise ScratchPayloadError(f"cannot write launch scaffolding: {e}") from e
    _log.info("scratch payload: wrote launch scaffolding into %s", directory)


def refresh_scaffolding(directory: str) -> None:
    """Migrate an installed Scratch project without modifying its .sb3."""
    sb3_path = find_project_file(directory)
    root = Path(directory)
    defaults = Path(DEFAULTS_DIR)
    try:
        shim = defaults.joinpath(ENGINE_SHIM).read_bytes()
        manifest = defaults.joinpath(ENGINE_PYPROJECT).read_bytes()
        main_py = root / "main.py"
        pyproject = root / "pyproject.toml"
        shim_changed = not main_py.is_file() or main_py.read_bytes() != shim
        manifest_changed = not pyproject.is_file() or pyproject.read_bytes() != manifest
        if shim_changed or manifest_changed:
            _validate_project(sb3_path)
            # A rollback may leave a valid environment stamp but restore the old launcher.
            (root / ".venv" / ".dartsnut_stamp").unlink(missing_ok=True)
        if manifest_changed:
            (root / "uv.lock").unlink(missing_ok=True)
            pyproject.write_bytes(manifest)
        if shim_changed:
            main_py.write_bytes(shim)
    except OSError as e:
        raise ScratchPayloadError(f"cannot refresh launch scaffolding: {e}") from e


def scratch_scaffolding_current(directory: str) -> bool:
    """Check both firmware-owned Scratch launch files without reading the project."""
    root = Path(directory)
    defaults = Path(DEFAULTS_DIR)
    return (
        (root / "main.py").read_bytes() == (defaults / ENGINE_SHIM).read_bytes()
        and (root / "pyproject.toml").read_bytes() == (defaults / ENGINE_PYPROJECT).read_bytes()
    )


def uses_scratch_engine(directory: str) -> bool:
    """Recognize the firmware's managed Scratch dependency manifest."""
    manifest = Path(directory) / "pyproject.toml"
    return (
        manifest.is_file()
        and is_scratch_payload(directory)
        and manifest.read_bytes() == (Path(DEFAULTS_DIR) / ENGINE_PYPROJECT).read_bytes()
    )


def prepare_payload(directory: str) -> str | None:
    """Validate and scaffold a staged payload if it is a Scratch project.

    Returns the project path when the payload is Scratch, or None when it is not
    (a Python game keeps the existing path). Raises ScratchPayloadError when the
    payload claims to be Scratch but is not runnable.
    """
    if not is_scratch_payload(directory):
        return None
    sb3_path = validate_payload(directory)
    root = Path(directory)
    # Never accept an uploader's virtualenv or dependency lock.
    for path in (root / ".venv", root / "uv.lock"):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    _scaffold_payload(directory)
    return sb3_path
