from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_shared_upgrade_runtime_directory_is_provisioned_independently():
    tmpfiles = (REPO_ROOT / "services" / "dartsnut.conf").read_text(
        encoding="utf-8"
    )
    setup = (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
    update = (REPO_ROOT / "update.sh").read_text(encoding="utf-8")

    assert tmpfiles == "d /run/dartsnut 0755 root root - -\n"
    for script in (setup, update):
        assert 'DARTSNUT_TMPFILES_SRC="${SERVICES_DIR}/dartsnut.conf"' in script
        assert 'DARTSNUT_TMPFILES_DST="/etc/tmpfiles.d/dartsnut.conf"' in script
        assert 'sudo systemd-tmpfiles --create "${DARTSNUT_TMPFILES_DST}"' in script
