"""Validation and scaffolding for Scratch 3 (.sb3) app payloads.

Pure file work over a staged payload directory: no devices, no network, no
runtime. That keeps it usable from the install path in ``core`` without
inverting the layering rule that ``runtime`` may import ``core`` but never the
reverse.

- A payload carries exactly one ``.sb3`` at its root, plus nothing else that
  matters. Zero or several is a hard failure, so an ambiguous payload is refused
  rather than resolved by directory order.
- The archive must open and contain a parseable ``project.json`` with targets.
- No extension may be declared that a device cannot provide. Speech,
  translation, and video sensing need a network endpoint or a camera. Refusing
  at install means an author learns immediately instead of a player finding out.
- Pen is supported.
- Custom extension URLs are refused: they are fetched at load time and a device
  may have no network.

The firmware, not the uploader, writes ``main.py`` and ``pyproject.toml``. That
is what makes a payload just a Scratch project, and it removes the channel a
user-supplied ``main.py`` would otherwise open.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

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
    return os.path.join(directory, entries[0])


def read_project_manifest(sb3_path: str) -> dict[str, Any]:
    """Read and parse project.json out of an .sb3 archive."""
    name = os.path.basename(sb3_path)
    try:
        with zipfile.ZipFile(sb3_path) as archive:
            try:
                raw = archive.read(PROJECT_MANIFEST)
            except KeyError as e:
                raise ScratchPayloadError(f"{name} has no {PROJECT_MANIFEST}") from e
    except ScratchPayloadError:
        raise
    except (zipfile.BadZipFile, OSError) as e:
        raise ScratchPayloadError(f"{name} is not a valid .sb3: {e}") from e

    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ScratchPayloadError(f"{name} has an unreadable {PROJECT_MANIFEST}: {e}") from e
    if not isinstance(manifest, dict):
        raise ScratchPayloadError(f"{name} manifest is not an object")
    if not isinstance(manifest.get("targets"), list) or not manifest["targets"]:
        raise ScratchPayloadError(f"{name} manifest has no targets")
    targets = manifest["targets"]
    if not all(isinstance(target, dict) for target in targets):
        raise ScratchPayloadError(f"{name} manifest contains an invalid target")
    if not any(target.get("isStage") for target in targets):
        raise ScratchPayloadError(f"{name} manifest has no stage target")
    return manifest


def declared_extensions(manifest: dict[str, Any]) -> set[str]:
    """Extension ids a project declares. Unknown shapes are ignored, not fatal."""
    declared = manifest.get("extensions")
    if not isinstance(declared, list):
        return set()
    return {str(item) for item in declared if item}


def unsupported_extensions(manifest: dict[str, Any]) -> set[str]:
    """The declared extensions this device cannot provide."""
    return declared_extensions(manifest) & UNSUPPORTED_EXTENSIONS


def custom_extension_urls(manifest: dict[str, Any]) -> list[str]:
    """Custom extension URLs, which cannot load without network."""
    urls = manifest.get("extensionURLs")
    if not isinstance(urls, dict):
        return []
    return [str(value) for value in urls.values() if value]


# Normalize costume artwork at import so the stage can size it from the viewBox.
_SVG_TAG = re.compile(rb"<svg\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_VIEWBOX = re.compile(rb"\bviewBox\s*=", re.IGNORECASE)
# Accepts unitless, px, and the common absolute units. A unit-bearing value is
# still a valid viewBox size: at 96 dpi one pt is 1.333 px, and Scratch only ever
# compares these numbers against each other for aspect, so the raw value is the
# honest thing to carry across rather than a lossy conversion.
_ATTR_WIDTH = re.compile(
    rb"\bwidth\s*=\s*[\"']([0-9.]+)\s*(?:px|pt|pc|in|cm|mm)?[\"']", re.IGNORECASE
)
_ATTR_HEIGHT = re.compile(
    rb"\bheight\s*=\s*[\"']([0-9.]+)\s*(?:px|pt|pc|in|cm|mm)?[\"']", re.IGNORECASE
)


def _add_viewbox(svg_bytes: bytes) -> bytes | None:
    """Return the SVG with a derived viewBox, or None when it cannot be derived.

    Idempotent: an SVG that already declares one is returned unchanged.
    """
    tag_match = _SVG_TAG.search(svg_bytes)
    if not tag_match:
        return None
    tag = tag_match.group(0)
    if _ATTR_VIEWBOX.search(tag):
        return svg_bytes
    width = _ATTR_WIDTH.search(tag)
    height = _ATTR_HEIGHT.search(tag)
    if not width or not height:
        return None
    w, h = width.group(1), height.group(1)
    new_tag = tag[:-1].rstrip() + b' viewBox="0 0 ' + w + b" " + h + b'">'
    return svg_bytes[:tag_match.start()] + new_tag + svg_bytes[tag_match.end():]


def normalize_vector_costumes(sb3_path: str, manifest: dict[str, Any]) -> int:
    """Rewrite costume SVGs that lack a viewBox, in place. Returns how many changed.

    The whole archive is rewritten rather than patched, because a ZIP cannot grow
    a member in place. Entries other than the changed SVGs are copied byte for
    byte, so a project that needs no change is not rewritten at all.
    """
    svg_names = {
        str(costume.get("md5ext") or "")
        for target in manifest.get("targets", [])
        if isinstance(target, dict)
        for costume in (target.get("costumes") or [])
        if isinstance(costume, dict)
        and (str(costume.get("md5ext") or "").lower().endswith(".svg")
             or str(costume.get("dataFormat") or "").lower() == "svg")
    }
    svg_names.discard("")
    if not svg_names:
        return 0

    replacements: dict[str, bytes] = {}
    unmeasurable: list[str] = []
    with zipfile.ZipFile(sb3_path) as archive:
        available = set(archive.namelist())
        for requested in sorted(svg_names):
            name = _resolve_asset_name(requested, available)
            if name is None:
                continue
            original = archive.read(name)
            updated = _add_viewbox(original)
            if updated is None:
                unmeasurable.append(name)
            elif updated != original:
                replacements[name] = updated

    if unmeasurable:
        raise ScratchPayloadError(
            "costume artwork has no viewBox and no width/height to derive one from, "
            "so this device cannot size it: " + ", ".join(unmeasurable[:3])
        )
    if not replacements:
        return 0

    directory = os.path.dirname(os.path.abspath(sb3_path))
    fd, temp_path = tempfile.mkstemp(prefix=".normalized.", suffix=".sb3", dir=directory)
    os.close(fd)
    try:
        with zipfile.ZipFile(sb3_path) as source, zipfile.ZipFile(temp_path, "w") as target:
            for item in source.infolist():
                data = replacements.get(item.filename)
                target.writestr(item, data if data is not None else source.read(item.filename))
        os.replace(temp_path, sb3_path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise
    _log.info("scratch payload: derived a viewBox for %d costume(s)", len(replacements))
    return len(replacements)


def _archive_asset_names(sb3_path: str) -> set[str]:
    try:
        with zipfile.ZipFile(sb3_path) as archive:
            return {
                name for name in archive.namelist()
                if name and not name.endswith("/")
            }
    except (zipfile.BadZipFile, OSError) as e:
        raise ScratchPayloadError(f"{os.path.basename(sb3_path)} is not a valid .sb3: {e}") from e


def _resolve_asset_name(name: str, available: set[str]) -> str | None:
    if name in available:
        return name
    basename = name.rsplit("/", 1)[-1]
    return basename if basename in available else None


def _validate_costume_assets(sb3_path: str, manifest: dict[str, Any]) -> None:
    available = _archive_asset_names(sb3_path)
    missing: list[str] = []
    for target in manifest.get("targets", []):
        for costume in target.get("costumes") or []:
            if not isinstance(costume, dict):
                continue
            name = str(costume.get("md5ext") or "")
            if not name or _resolve_asset_name(name, available) is None:
                missing.append(name or "<unnamed costume>")
    if missing:
        raise ScratchPayloadError(
            "costume artwork is missing from the project archive: " + ", ".join(sorted(set(missing))[:3])
        )


def _validated_manifest(sb3_path: str) -> dict[str, Any]:
    manifest = read_project_manifest(sb3_path)
    refused = unsupported_extensions(manifest)
    if refused:
        raise ScratchPayloadError(
            "project uses extensions this device does not support: "
            + ", ".join(sorted(refused))
        )
    urls = custom_extension_urls(manifest)
    if urls:
        raise ScratchPayloadError(
            "project loads custom extensions, which a device cannot fetch: "
            + ", ".join(urls[:3])
        )
    _validate_costume_assets(sb3_path, manifest)
    return manifest

def validate_payload(directory: str) -> str:
    """Validate and normalize a staged payload; return its project file path."""
    sb3_path = find_project_file(directory)
    manifest = _validated_manifest(sb3_path)
    # Fix vector costumes in place before the payload is accepted, so what the
    # device runs is what was validated.
    normalize_vector_costumes(sb3_path, manifest)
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
            _validated_manifest(sb3_path)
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
