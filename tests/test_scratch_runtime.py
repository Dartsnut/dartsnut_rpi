"""Behaviour tests for the shared Scratch runtime's provisioning state.

The seam is the module's public predicates, because that is what the launch gate
and the boot provisioner actually consume. Install runs a real subprocess, so it
is stubbed at the process boundary rather than deeper — what these assert is the
stamp's meaning, not npm's behaviour.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from runtime import scratch_runtime

# Captured before any autouse fixture swaps them, for the installer's own tests.
_REAL_ENSURE_NODE = scratch_runtime.ensure_node
_REAL_NODE_INSTALLED = scratch_runtime.node_installed


@pytest.fixture()
def runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "scratch-runtime"
    monkeypatch.setattr(scratch_runtime, "RUNTIME_ROOT", str(directory))
    return directory


@pytest.fixture()
def bundled_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for the bundled runner sources, so tests do not depend on them."""
    source = tmp_path / "bundled"
    source.mkdir()
    for name in scratch_runtime.BUNDLED_SOURCE_FILES:
        (source / name).write_text(f"// {name}\n", encoding="utf-8")
    (source / scratch_runtime.MANIFEST_FILENAME).write_text(
        '{"dependencies": {"gl": "9.0.0-rc.10"}}', encoding="utf-8"
    )
    # The lockfile is part of the install fingerprint: a changed pin set has to
    # invalidate an existing runtime.
    (source / scratch_runtime.LOCKFILE_FILENAME).write_text(
        '{"lockfileVersion": 3, "packages": {}}', encoding="utf-8"
    )
    monkeypatch.setattr(scratch_runtime, "BUNDLED_SOURCES_DIR", str(source))
    return source


@pytest.fixture(autouse=True)
def modules_load(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The load check spawns real Node against a fake tree; stub the verdict."""
    calls: list[str] = []

    def _loads(directory: str) -> bool:
        calls.append(directory)
        return True

    monkeypatch.setattr(scratch_runtime, "_modules_load", _loads)
    return calls


@pytest.fixture(autouse=True)
def fixed_abi(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the Node ABI so these tests do not depend on the host's Node."""
    # Prime the cache instead of replacing node_abi, so the ABI tests below can
    # still exercise the real probe.
    monkeypatch.setattr(scratch_runtime, "_abi_cache", ("node", "115"))
    monkeypatch.setattr(scratch_runtime, "_node_bin", lambda: "node")


@pytest.fixture(autouse=True)
def node_present(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Treat Node as already provisioned; these tests are about the runtime.

    `is_installed` and `ensure_installed` both gate on the vendored Node, which
    otherwise downloads a real linux-arm64 tarball. Tests for the installer
    itself restore the real `ensure_node`.
    """
    calls: list[int] = []
    monkeypatch.setattr(scratch_runtime, "ensure_node", lambda: calls.append(1) or True)
    monkeypatch.setattr(scratch_runtime, "node_installed", lambda: True)
    return calls


@pytest.fixture()
def real_ensure_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the real installer for tests that drive it directly."""
    monkeypatch.setattr(scratch_runtime, "ensure_node", _REAL_ENSURE_NODE)
    monkeypatch.setattr(scratch_runtime, "node_installed", _REAL_NODE_INSTALLED)


def _fake_install(succeeds: bool = True):
    calls: list[str] = []

    def _install(directory: str) -> None:
        calls.append(directory)
        if not succeeds:
            raise RuntimeError("npm install failed (1): offline")
        # A real npm install creates node_modules; readiness requires it.
        os.makedirs(os.path.join(directory, "node_modules"), exist_ok=True)

    _install.calls = calls  # type: ignore[attr-defined]
    return _install


# --- Readiness ----------------------------------------------------------------


def test_not_installed_before_anything_ran(runtime_dir: Path, bundled_sources: Path) -> None:
    assert scratch_runtime.is_installed() is False
    assert scratch_runtime.installed_node_abi() == ""


def test_installed_after_a_successful_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())

    assert scratch_runtime.ensure_installed() is True
    assert scratch_runtime.is_installed() is True
    assert scratch_runtime.installed_node_abi() == "115"


def test_a_missing_node_modules_means_not_installed(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        scratch_runtime,
        "_run_npm_install",
        lambda directory: (_ for _ in ()).throw(RuntimeError("no")),
    )
    scratch_runtime.ensure_installed()
    # Stamp absent -> definitely not installed.
    assert scratch_runtime.is_installed() is False


def test_an_abi_change_invalidates_an_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure a file-exists check misses: webgl.node is there but unusable."""
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True
    assert scratch_runtime.is_installed() is True

    # Node is upgraded: the compiled binding still exists on disk, but it was
    # built for a different ABI.
    monkeypatch.setattr(scratch_runtime, "node_abi", lambda: "137")

    assert scratch_runtime.is_installed() is False
    # The recorded ABI is what tells the two failure modes apart.
    assert scratch_runtime.installed_node_abi() == "115"


def test_a_source_change_invalidates_an_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True

    # A firmware update ships a new runner.
    (bundled_sources / "sb3_runner.js").write_text("// changed\n", encoding="utf-8")

    assert scratch_runtime.is_installed() is False


def test_a_manifest_change_invalidates_an_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True

    (bundled_sources / scratch_runtime.MANIFEST_FILENAME).write_text(
        '{"dependencies": {"gl": "10.0.0"}}', encoding="utf-8"
    )

    assert scratch_runtime.is_installed() is False


def test_a_stamp_from_an_older_firmware_does_not_count(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True
    stamp = runtime_dir / scratch_runtime.STAMP_FILENAME
    stored = stamp.read_text(encoding="utf-8")
    stamp.write_text(stored.replace(scratch_runtime.STAMP_VERSION, "v0:"), encoding="utf-8")

    assert scratch_runtime.is_installed() is False


# --- Install behaviour --------------------------------------------------------


def test_install_is_idempotent(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _fake_install()
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", install)

    assert scratch_runtime.ensure_installed() is True
    assert scratch_runtime.ensure_installed() is True

    # A second call with a current stamp must not reinstall.
    assert len(install.calls) == 1


def test_force_reinstalls(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _fake_install()
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", install)

    scratch_runtime.ensure_installed()
    scratch_runtime.ensure_installed(force=True)

    assert len(install.calls) == 2


def test_a_failed_install_leaves_no_stamp(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install(succeeds=False))

    assert scratch_runtime.ensure_installed() is False
    assert not (runtime_dir / scratch_runtime.STAMP_FILENAME).exists()
    assert scratch_runtime.is_installed() is False


def test_a_failed_reinstall_clears_a_previous_stamp(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted upgrade must not leave the old stamp claiming success."""
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    scratch_runtime.ensure_installed()
    stamp = runtime_dir / scratch_runtime.STAMP_FILENAME
    assert stamp.exists()

    (bundled_sources / "sb3_runner.js").write_text("// changed\n", encoding="utf-8")
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install(succeeds=False))
    assert scratch_runtime.ensure_installed() is False

    assert not stamp.exists()


def test_install_copies_the_bundled_sources(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())

    scratch_runtime.ensure_installed()

    # The runner has to sit beside node_modules or its requires do not resolve.
    for name in scratch_runtime.BUNDLED_SOURCE_FILES:
        assert (runtime_dir / name).is_file(), name
    assert (runtime_dir / scratch_runtime.MANIFEST_FILENAME).is_file()


def test_unreadable_bundled_sources_fail_without_raising(
    runtime_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(scratch_runtime, "BUNDLED_SOURCES_DIR", str(tmp_path / "missing"))

    assert scratch_runtime.ensure_installed() is False
    assert scratch_runtime.is_installed() is False


# --- Launch-time install ------------------------------------------------------


def test_launch_install_runs_in_the_background(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller is the display thread: it must never wait for npm ci."""
    import threading
    import time

    release = threading.Event()
    done: list[bool] = []

    def _slow_install(directory: str) -> None:
        release.wait(timeout=5)
        os.makedirs(os.path.join(directory, "node_modules"), exist_ok=True)

    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _slow_install)
    started = time.monotonic()
    started_worker = scratch_runtime.start_install_async(on_done=done.append)
    elapsed = time.monotonic() - started

    try:
        assert started_worker is True
        assert elapsed < 1.0, f"start_install_async blocked for {elapsed:.2f}s"
    finally:
        release.set()
        for _ in range(100):
            if done:
                break
            time.sleep(0.05)

    assert done == [True]
    assert scratch_runtime.is_installed() is True


def test_a_second_launch_does_not_start_a_second_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two taps during one install: the second must join, not stack an npm run."""
    import threading
    import time

    release = threading.Event()
    installs: list[str] = []

    def _slow_install(directory: str) -> None:
        installs.append(directory)
        release.wait(timeout=5)
        os.makedirs(os.path.join(directory, "node_modules"), exist_ok=True)

    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _slow_install)

    assert scratch_runtime.start_install_async() is True
    assert scratch_runtime.start_install_async() is False

    release.set()
    for _ in range(100):
        if scratch_runtime.is_installed():
            break
        time.sleep(0.05)

    assert len(installs) == 1


def test_a_transient_failure_is_retried_before_reporting(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that is briefly offline must recover without a second tap."""
    import time

    calls: list[int] = []
    results: list[bool] = []

    def _fails_once(directory: str) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("offline")
        os.makedirs(os.path.join(directory, "node_modules"), exist_ok=True)

    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fails_once)
    monkeypatch.setattr(scratch_runtime, "RETRY_BACKOFF_SECONDS", (0.01, 0.01))

    assert scratch_runtime.start_install_async(on_done=results.append) is True
    for _ in range(200):
        if results:
            break
        time.sleep(0.02)

    assert len(calls) == 2, "the second attempt must happen without a new launch"
    assert results == [True]
    assert scratch_runtime.is_installed() is True


def test_a_failed_launch_install_reports_failure_and_allows_a_retry(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    results: list[bool] = []
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install(succeeds=False))
    monkeypatch.setattr(scratch_runtime, "RETRY_BACKOFF_SECONDS", (0.01,))

    assert scratch_runtime.start_install_async(on_done=results.append) is True
    for _ in range(200):
        if results:
            break
        time.sleep(0.02)

    assert results == [False], "retries exhausted means one failure report"
    assert scratch_runtime.is_installed() is False
    # The next launch must be able to try again.
    assert scratch_runtime.start_install_async() is True


# --- Node install -------------------------------------------------------------


def _fake_node_tarball(tmp_path: Path) -> Path:
    """An archive shaped like the official one: one top-level dir with bin/."""
    import tarfile

    name = f"node-v{scratch_runtime.NODE_VERSION}-linux-arm64"
    source = tmp_path / name
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "node").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (source / "bin" / "node").chmod(0o755)
    (source / "lib").mkdir()
    archive = tmp_path / f"{name}.tar.xz"
    with tarfile.open(archive, "w:xz") as tar:
        tar.add(source, arcname=name)
    return archive


def test_ensure_node_strips_the_top_level_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_ensure_node
) -> None:
    """`bin/node` must land at the root, not under node-vX-linux-arm64/."""
    import hashlib

    archive = _fake_node_tarball(tmp_path)
    root = tmp_path / "node-root"
    monkeypatch.setattr(scratch_runtime, "NODE_ROOT", str(root))
    monkeypatch.setattr(
        scratch_runtime, "NODE_LINUX_ARM64_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(
        scratch_runtime, "_download_file", lambda url, dest, sha: shutil.copy2(archive, dest)
    )
    # Real node_installed: the gate must flip only once the binary is in place.
    monkeypatch.setattr(scratch_runtime, "node_abi", lambda: "115")

    assert scratch_runtime.ensure_node() is True
    assert (root / "bin" / "node").is_file()
    assert (root / "lib").is_dir()


def test_ensure_node_rejects_a_checksum_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_ensure_node
) -> None:
    """The tarball becomes an executable we launch, so the hash is load-bearing."""
    archive = _fake_node_tarball(tmp_path)
    root = tmp_path / "node-root"
    monkeypatch.setattr(scratch_runtime, "NODE_ROOT", str(root))
    monkeypatch.setattr(scratch_runtime, "NODE_LINUX_ARM64_SHA256", "0" * 64)

    # Serve the archive through the real verifier: the hash must reject it.
    class _Response:
        def __init__(self) -> None:
            self._data = archive.read_bytes()
            self._pos = 0

        def read(self, n: int) -> bytes:
            chunk = self._data[self._pos:self._pos + n]
            self._pos += len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(scratch_runtime.urllib.request, "urlopen", lambda url, timeout: _Response())

    assert scratch_runtime.ensure_node() is False
    assert not (root / "bin" / "node").exists()


def test_ensure_node_skips_transfer_when_already_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_ensure_node
) -> None:
    monkeypatch.setattr(scratch_runtime, "NODE_ROOT", str(tmp_path))
    monkeypatch.setattr(scratch_runtime, "node_installed", lambda: True)
    downloaded: list[str] = []
    monkeypatch.setattr(
        scratch_runtime, "_download_file", lambda url, dest, sha: downloaded.append(url)
    )

    assert scratch_runtime.ensure_node() is True
    assert downloaded == []


def test_stale_node_staging_dirs_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_ensure_node
) -> None:
    """A SIGKILLed install leaves staging behind; it must not accumulate.

    update.sh restarts the service, which SIGKILLs a running install before
    TemporaryDirectory can clean up. Observed on a device as orphaned tmp??????/
    dirs holding partial tarballs.
    """
    parent = tmp_path / "dartsnut"
    parent.mkdir()
    stale = parent / "tmpab12cd34"
    stale.mkdir()
    (stale / "node-v20.19.2-linux-arm64.tar.xz").write_bytes(b"partial")

    # A directory that merely starts with "tmp" but is not ours must survive.
    unrelated = parent / "tmpbackups"
    unrelated.mkdir()
    (unrelated / "notes.txt").write_text("keep me", encoding="utf-8")

    monkeypatch.setattr(scratch_runtime, "NODE_ROOT", str(parent / "node"))

    scratch_runtime._remove_stale_node_staging()

    assert not stale.exists(), "orphaned staging must be removed"
    assert unrelated.is_dir(), "must not delete a dir that only looks similar"


def test_node_installed_requires_the_vendored_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, real_ensure_node
) -> None:
    """A device with apt's /usr/bin/node must not look provisioned."""
    monkeypatch.setattr(scratch_runtime, "NODE_ROOT", str(tmp_path / "missing"))
    monkeypatch.setattr(scratch_runtime, "node_abi", lambda: "115")

    assert scratch_runtime.node_installed() is False


def test_a_runtime_install_fails_when_node_cannot_be_provisioned(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "ensure_node", lambda: False)

    assert scratch_runtime.ensure_installed() is False
    assert scratch_runtime.is_installed() is False


def test_npm_staging_stays_out_of_tmp(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device's /tmp is a 454 MB tmpfs; the tree unpacks to ~324 MB."""
    seen: dict[str, str] = {}

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def _run(command, **kwargs):
        seen.update(kwargs.get("env") or {})
        os.makedirs(os.path.join(kwargs["cwd"], "node_modules"), exist_ok=True)
        return _Result()

    monkeypatch.setattr(scratch_runtime.subprocess, "run", _run)
    scratch_runtime.ensure_installed()

    assert seen["TMPDIR"] == scratch_runtime.runtime_dir()
    assert seen["npm_config_cache"].startswith(scratch_runtime.runtime_dir())


def test_a_valid_stamp_without_vendored_node_is_not_installed(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrade path: 2.2.0 stamped a runtime whose Node came from apt.

    Those devices have a valid stamp and no /var/lib/dartsnut/node. Treating
    them as installed would keep them on the apt binary forever, which is the
    dependency this provisioning exists to drop.
    """
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    scratch_runtime.ensure_installed()
    assert scratch_runtime.is_installed() is True

    # Simulate the upgrade: stamp survives, vendored Node does not.
    monkeypatch.setattr(scratch_runtime, "node_installed", lambda: False)

    assert scratch_runtime.is_installed() is False, "must re-provision, not trust the stamp"


# --- Node ABI ----------------------------------------------------------------


def test_node_abi_is_cached_per_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class _Result:
        def __init__(self, out: str) -> None:
            self.returncode = 0
            self.stdout = out

    def _run(command, **kwargs):
        calls.append(list(command))
        return _Result("115\n")

    monkeypatch.setattr(scratch_runtime.subprocess, "run", _run)
    monkeypatch.setattr(scratch_runtime, "_abi_cache", (None, None))
    monkeypatch.setattr(scratch_runtime, "_node_bin", lambda: "/usr/bin/node")

    assert scratch_runtime.node_abi() == "115"
    assert scratch_runtime.node_abi() == "115"
    assert len(calls) == 1, "the ABI must not be re-probed on every call"


def test_node_abi_is_empty_when_node_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scratch_runtime, "_abi_cache", (None, None))
    monkeypatch.setattr(scratch_runtime, "_node_bin", lambda: "/nonexistent/node")

    def _run(command, **kwargs):
        raise FileNotFoundError("no node")

    monkeypatch.setattr(scratch_runtime.subprocess, "run", _run)

    assert scratch_runtime.node_abi() == ""
    # Without an ABI there is no trustworthy stamp, so nothing is installed.
    assert scratch_runtime.expected_stamp() == ""
    assert scratch_runtime.is_installed() is False


def test_a_lockfile_change_invalidates_an_install(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True

    (bundled_sources / scratch_runtime.LOCKFILE_FILENAME).write_text(
        '{"lockfileVersion": 3, "packages": {"x": {"version": "1"}}}', encoding="utf-8"
    )

    assert scratch_runtime.is_installed() is False


def test_install_uses_the_lockfile_not_the_manifest(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`npm ci` installs the pinned tree and fails loudly on a mismatch.

    `npm install` would resolve ranges fresh on every device and could leave a
    module behind that the fingerprint no longer describes.
    """
    commands: list[list[str]] = []

    def _run(command, **kwargs):
        commands.append(list(command))
        import os as _os
        _os.makedirs(_os.path.join(kwargs.get("cwd", "."), "node_modules"), exist_ok=True)

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""
        return _R()

    monkeypatch.setattr(scratch_runtime.subprocess, "run", _run)
    assert scratch_runtime.ensure_installed() is True

    npm_calls = [c for c in commands if c and c[0].endswith(("npm", "npm.cmd"))]
    assert npm_calls, "no npm invocation recorded"
    assert "ci" in npm_calls[0], f"expected npm ci, got {npm_calls[0]}"
    # The lockfile has to be staged beside the manifest or ci cannot run.
    assert (runtime_dir / scratch_runtime.LOCKFILE_FILENAME).is_file()


def test_a_tree_that_cannot_be_required_is_not_stamped(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The device proved this: an install can succeed and still be unloadable.

    jsdom 30 installed cleanly on Node 20 and then threw at require time. A
    stamp would have certified it as ready and failed on every launch.
    """
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    monkeypatch.setattr(scratch_runtime, "_modules_load", lambda directory: False)

    assert scratch_runtime.ensure_installed() is False
    assert not (runtime_dir / scratch_runtime.STAMP_FILENAME).exists()
    assert scratch_runtime.is_installed() is False


def test_the_load_check_runs_after_installing_and_before_stamping(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch, modules_load
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())

    assert scratch_runtime.ensure_installed() is True
    assert modules_load == [str(runtime_dir)]


def test_the_load_check_names_the_modules_it_requires() -> None:
    # Both of these have broken on a device by installing cleanly and then
    # throwing at require time: jsdom needs a newer Node than the image ships,
    # and gl's native binding can be left unbuilt by its install step.
    assert "jsdom" in scratch_runtime.REQUIRED_MODULES
    assert "gl" in scratch_runtime.REQUIRED_MODULES


def test_requiring_gl_does_not_need_an_x_display() -> None:
    """The reason gl used to be excluded from the load check was wrong.

    Requiring the package only loads its JS and resolves the binding file;
    creating a context is what talks to GLX. Provisioning runs without DISPLAY,
    so if this ever regresses, every install would be refused on a device.
    """
    script = "require('gl');"
    import os
    import subprocess
    import shutil

    node = shutil.which("node")
    if node is None or not os.path.isdir(
        os.path.join(scratch_runtime.BUNDLED_SOURCES_DIR, "node_modules", "gl")
    ):
        import pytest

        pytest.skip("no local node_modules/gl to load")

    env = {key: value for key, value in os.environ.items() if key != "DISPLAY"}
    result = subprocess.run(
        [node, "-e", script],
        cwd=scratch_runtime.BUNDLED_SOURCES_DIR,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_the_stamp_is_dropped_before_npm_runs(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch must not start on a half-installed tree.

    `npm ci` deletes node_modules and rebuilds it. The previous stamp stayed in
    place across that window, so the launch gate certified a runtime whose
    binding was gone: on a device this produced "Could not locate the bindings
    file" from the runner instead of "Preparing game...".

    The stamp must be gone by the time the install starts, not merely when it
    finishes.
    """
    # Get a good install in place first.
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True
    stamp = runtime_dir / scratch_runtime.STAMP_FILENAME
    assert stamp.exists()

    # Now force a reinstall and check the stamp is already gone when it runs.
    seen: list[bool] = []

    def _install(directory: str) -> None:
        seen.append(stamp.exists())
        os.makedirs(os.path.join(directory, "node_modules"), exist_ok=True)

    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _install)
    assert scratch_runtime.ensure_installed(force=True) is True
    assert seen == [False], f"stamp survived into the install: {seen}"
    assert stamp.exists(), "a successful install must stamp again"


def test_a_failed_install_leaves_no_stamp_behind(
    runtime_dir: Path, bundled_sources: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install())
    assert scratch_runtime.ensure_installed() is True

    monkeypatch.setattr(scratch_runtime, "_run_npm_install", _fake_install(succeeds=False))
    assert scratch_runtime.ensure_installed(force=True) is False
    assert not (runtime_dir / scratch_runtime.STAMP_FILENAME).exists()
    assert scratch_runtime.is_installed() is False
