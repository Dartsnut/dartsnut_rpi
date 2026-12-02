import os
import subprocess
from pathlib import Path


import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UV_ENV_SCRIPT = REPO_ROOT / "scripts" / "uv_env.sh"
UPDATE_SCRIPT = REPO_ROOT / "update.sh"
SETUP_SCRIPT = REPO_ROOT / "setup.sh"


def _write_fake_project(tmp_path: Path, uv_script: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                "dependencies = [",
                '    "bluezero==0.9.1",',
                '    "pygame-ce==2.5.7",',
                '    "pybluez-dartsnut==0.30",',
                "]",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("canonical lock\n", encoding="utf-8")
    uv = repo / "uv"
    uv.write_text(uv_script.replace("\n", "\n" + '''if [ "$1" = "venv" ]; then
    mkdir -p .venv/bin
    ln -sf "${TEST_NEW_PYTHON:-/usr/bin/python3}" .venv/bin/python
fi
''', 1), encoding="utf-8")
    uv.chmod(0o755)
    return repo


def _run_refresh(
    repo: Path,
    log: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            "-c",
            f'sleep() {{ printf "sleep %s\\n" "$1" >> "$UV_CALL_LOG"; }}; source "{UV_ENV_SCRIPT}"; refresh_uv_project',
        ],
        cwd=repo,
        env={
            **os.environ,
            "REPO_DIR": str(repo),
            "UV_CALL_LOG": str(log),
            "UV_SYNC_MAX_ATTEMPTS": "3",
            "UV_DEFAULT_INDEX": "https://pypi.org/simple",
            **(extra_env or {}),
        },
        text=True,
        capture_output=True,
    )


def _run_setup(
    repo: Path,
    log: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            "-c",
            f'source "{UV_ENV_SCRIPT}"; setup_uv_project',
        ],
        cwd=repo,
        env={
            **os.environ,
            "REPO_DIR": str(repo),
            "UV_CALL_LOG": str(log),
            "UV_SYNC_MAX_ATTEMPTS": "3",
            "UV_DEFAULT_INDEX": "https://pypi.org/simple",
            **(extra_env or {}),
        },
        text=True,
        capture_output=True,
    )


def test_setup_recreates_existing_venv_without_system_site_packages(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "sync" ] && exit 0
[ "$1" = "run" ] && exit 0
exit 3
""",
    )
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pyvenv.cfg").write_text(
        "include-system-site-packages = false\n",
        encoding="utf-8",
    )
    log = tmp_path / "uv.log"

    result = _run_setup(repo, log)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
        "run python -c import gi",
    ]


@pytest.mark.parametrize("minor", [11, 12, 13, 14])
def test_refresh_selects_a_compatible_python(tmp_path: Path, minor: int) -> None:
    repo = _write_fake_project(
        tmp_path,
        '''#!/bin/sh
if [ "$1" = "venv" ]; then
    printf '%s\\n' "$UV_PYTHON" > "$UV_CALL_LOG"
fi
''',
    )
    python = repo / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    base = tmp_path / f"python3.{minor}"
    python.write_text(f'#!/bin/sh\n' + (f'printf "%s\\n" "{base}"\n' if minor >= 13 else 'exit 1\n'))
    python.chmod(0o755)
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 0, result.stderr
    if minor >= 13:
        assert log.read_text().strip() == str(base)
    else:
        assert log.read_text().strip() in {"3.13", "/usr/bin/python3"}


def test_failed_native_binding_setup_keeps_the_previous_environment(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        '''#!/bin/sh
if [ "$1" = "pip" ]; then
    printf '%s\\n' "$*" > "$UV_CALL_LOG"
    exit 9
fi
''',
    )
    old_venv = repo / ".venv"
    old_venv.mkdir()
    (old_venv / "previous").touch()
    python = tmp_path / "managed-python"
    python.write_text("#!/bin/sh\nexit 1\n")
    python.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("cc", "pkg-config"):
        (tools / name).symlink_to("/usr/bin/true")
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log, {"TEST_NEW_PYTHON": str(python), "PATH": f"{tools}:{os.environ['PATH']}"})

    assert result.returncode == 9
    assert log.read_text().split()[-1] == "dbus-python==1.4.0"
    assert (old_venv / "previous").exists()


def test_refresh_uv_project_cleans_corrupt_wheel_cache_and_retries(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    if [ ! -f "$REPO_DIR/sync_failed_once" ]; then
        touch "$REPO_DIR/sync_failed_once"
        echo 'error: Failed to install: pygobject-3.50.2-cp313-cp313-linux_aarch64.whl (pygobject==3.50.2)' >&2
        echo '  Caused by: The wheel is invalid: Metadata field Name not found' >&2
        exit 1
    fi
    [ "$2" = "--inexact" ] && [ "$3" = "--refresh-package" ] && [ "$4" = "pygobject" ] && exit 0
    exit 2
fi
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "cache" ] && [ "$2" = "clean" ] && [ "$3" = "pygobject" ] && exit 0
[ "$1" = "run" ] && exit 0
[ "$1" = "pip" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "cache clean pygobject",
        "sleep 2",
        "sync --inexact --refresh-package pygobject",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
        "run python -c import gi",
    ]


def test_refresh_uv_project_retries_transient_sync_failures_with_backoff(
    tmp_path: Path,
) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    count_file="$REPO_DIR/sync_count"
    count=0
    [ -f "$count_file" ] && count="$(cat "$count_file")"
    count=$((count + 1))
    printf '%s' "$count" > "$count_file"
    [ "$count" -lt 3 ] && echo 'error: network down' >&2 && exit 1
    exit 0
fi
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "run" ] && exit 0
[ "$1" = "pip" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "sleep 2",
        "sync --inexact",
        "sleep 4",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
        "run python -c import gi",
    ]


def test_refresh_uv_project_cleans_root_cache_on_cache_write_error(
    tmp_path: Path,
) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    if [ ! -f "$REPO_DIR/root_cache_cleaned" ]; then
        echo 'error: Failed to write to the client cache' >&2
        echo '  Caused by: failed to create directory `/root/.cache/uv/simple-v21/pypi`: Bad message (os error 74)' >&2
        exit 2
    fi
    exit 0
fi
[ "$1" = "cache" ] && [ "$2" = "clean" ] && [ "$3" = "--force" ] && touch "$REPO_DIR/root_cache_cleaned" && exit 0
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "run" ] && exit 0
[ "$1" = "pip" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "cache clean --force",
        "sleep 2",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
        "run python -c import gi",
    ]


def test_refresh_uv_project_requests_forcefsck_when_cache_clean_finds_fs_corruption(
    tmp_path: Path,
) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    echo 'error: Failed to write to the client cache' >&2
    echo '  Caused by: failed to create directory `/root/.cache/uv/simple-v21/pypi`: Bad message (os error 74)' >&2
    exit 2
fi
if [ "$1" = "cache" ] && [ "$2" = "clean" ] && [ "$3" = "--force" ]; then
    echo 'error: Failed to clear cache at: /root/.cache/uv' >&2
    echo '  Caused by: Structure needs cleaning (os error 117)' >&2
    exit 117
fi
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"
    forcefsck = tmp_path / "forcefsck"
    marker = tmp_path / "dartsnut_update_pending"

    result = _run_refresh(
        repo,
        log,
        {
            "FORCEFSCK_PATH": str(forcefsck),
            "DARTSNUT_UPDATE_PENDING_MARKERS": str(marker),
        },
    )

    assert result.returncode == 117
    assert forcefsck.is_file()
    assert marker.read_text(encoding="utf-8") == "pending\n"
    assert "requesting filesystem check on next boot" in result.stdout
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "cache clean --force",
    ]


def test_refresh_uv_project_fails_before_verify_when_sync_retry_cannot_recover(
    tmp_path: Path,
) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    echo 'error: network down' >&2
    exit 1
fi
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "run" ] && exit 7
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 1
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "sleep 2",
        "sync --inexact",
        "sleep 4",
        "sync --inexact",
    ]


def test_verify_helpers_require_force_reinstall_success(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
[ "$1" = "sync" ] && exit 0
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
if [ "$1" = "run" ]; then
    [ "$*" = "run python -c import bluezero" ] && exit 0
    [ -f "$REPO_DIR/pygame_installed" ] && exit 0
    exit 1
fi
if [ "$1" = "pip" ]; then
    [ "$2" = "install" ] && [ "$3" = "--force-reinstall" ] && [ "$5" = "pygame-ce==2.5.7" ] && exit 9
fi
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 9
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "pip install --force-reinstall --no-deps pygame-ce==2.5.7",
    ]


def test_refresh_uv_project_requires_system_dbus_after_sync(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "sync" ] && exit 0
if [ "$1" = "run" ]; then
    case "$*" in
        *"import pygame"*|*"import bluetooth"*|*"import bluezero"*|*"import gi"*) exit 0 ;;
        *"import dbus"*) exit 11 ;;
    esac
fi
[ "$1" = "pip" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 1
    assert "python3-dbus" in result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
    ]


def test_refresh_uv_project_verifies_uv_managed_bluezero(
    tmp_path: Path,
) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
[ "$1" = "venv" ] && [ "$2" = "--system-site-packages" ] && exit 0
[ "$1" = "sync" ] && exit 0
[ "$1" = "run" ] && exit 0
[ "$1" = "pip" ] && exit 9
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "venv --system-site-packages",
        "sync --inexact",
        "run python -c import bluezero",
        "run python -c import pygame; pygame.Surface",
        "run python -c import bluetooth; import bluetooth._bluetooth",
        "run python -c import dbus",
        "run python -c import gi",
    ]


def test_update_script_stops_when_uv_refresh_fails() -> None:
    script = UPDATE_SCRIPT.read_text(encoding="utf-8")

    assert 'refresh_uv_project || exit $?' in script


def test_setup_script_stops_when_uv_setup_fails() -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")

    assert 'setup_uv_project || exit $?' in script


def test_native_dbus_comes_from_system_package_and_bluezero_is_uv_managed() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    system_packages = (REPO_ROOT / "system-packages.txt").read_text(encoding="utf-8")

    assert "dbus-python" not in pyproject
    assert "bluezero==0.9.1" in pyproject
    assert "python3-dbus" in system_packages
    assert "python3-gi" in system_packages


def test_refresh_uv_project_passes_selected_index_to_all_uv_commands(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s|%s\n' "$UV_DEFAULT_INDEX" "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    printf 'temporary mirror lock\n' > "$REPO_DIR/uv.lock"
    exit 0
fi
[ "$1" = "venv" ] && exit 0
[ "$1" = "run" ] && exit 0
[ "$1" = "pip" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(
        repo,
        log,
        {"UV_DEFAULT_INDEX": "https://mirrors.ustc.edu.cn/pypi/simple"},
    )

    assert result.returncode == 0, result.stderr
    assert all(
        line.startswith("https://mirrors.ustc.edu.cn/pypi/simple|")
        for line in log.read_text(encoding="utf-8").splitlines()
    )
    assert (repo / "uv.lock").read_text(encoding="utf-8") == "canonical lock\n"


def test_refresh_uv_project_restores_lock_after_failure(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    printf 'failed mirror lock\n' > "$REPO_DIR/uv.lock"
    exit 9
fi
[ "$1" = "venv" ] && exit 0
exit 3
""",
    )
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log, {"UV_SYNC_MAX_ATTEMPTS": "1"})

    assert result.returncode == 9
    assert (repo / "uv.lock").read_text(encoding="utf-8") == "canonical lock\n"


def test_select_uv_default_index_uses_helper_when_environment_is_missing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    helper = repo / "update_sources.py"
    helper.write_text(
        'print("https://mirrors.ustc.edu.cn/pypi/simple")\n',
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            "bash",
            "-c",
            f'unset UV_DEFAULT_INDEX; source "{UV_ENV_SCRIPT}"; select_uv_default_index; printf "%s" "$UV_DEFAULT_INDEX"',
        ],
        cwd=repo,
        env={**os.environ, "REPO_DIR": str(repo)},
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("https://mirrors.ustc.edu.cn/pypi/simple")


def test_refresh_uv_project_restores_previous_venv_when_sync_fails(tmp_path: Path) -> None:
    repo = _write_fake_project(
        tmp_path,
        """#!/bin/sh
printf '%s\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "sync" ]; then
    echo 'error: libfontconfig missing' >&2
    exit 1
fi
[ "$1" = "venv" ] && exit 0
exit 3
""",
    )
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pyvenv.cfg").write_text(
        "include-system-site-packages = true\n",
        encoding="utf-8",
    )
    (repo / ".venv" / "site-packages").mkdir()
    (repo / ".venv" / "site-packages" / "pygame").mkdir()
    log = tmp_path / "uv.log"

    result = _run_refresh(repo, log, {"UV_SYNC_MAX_ATTEMPTS": "1"})

    assert result.returncode == 1
    assert (repo / ".venv" / "site-packages" / "pygame").is_dir()
    assert not list(repo.glob(".venv.previous.*"))
