"""Widget lifecycle: page/widget process start, term, restart, update checks."""
from __future__ import annotations

import copy
import json
import logging
import os
import signal
import threading
import time
from multiprocessing import shared_memory
import subprocess
import base64
import tempfile
import requests
from PIL import Image

from core.helpers import (
    get_user_data_store_path,
    app_dir,
    repo_root,
    uv_run_script_command,
    app_python_command,
    subprocess_launch_kwargs,
    signal_process_group,
    terminate_process_group,
)
from core.app_env import (
    app_venv_ready,
    app_venv_setup_failed,
    ensure_app_venv,
    ensure_app_venv_after_extract,
    install_app_tarball,
    reset_app_environment_async,
)
from core.app_metadata import read_app_metadata, resolve_app_metadata, write_app_metadata
from core.retry import retry_with_backoff
from core.scratch_payload import find_project_file, is_scratch_payload, uses_scratch_engine
from domain.app_context import AppContext
from runtime.api_token_store import build_api_headers
from runtime.snackbar_display import (
    FAILED_TO_RESET_ENVIRONMENT_MESSAGE,
    SETTING_UP_ENVIRONMENT_MESSAGE,
    dismiss_snackbar,
    show_snackbar,
)

_log = logging.getLogger(__name__)

# Throttling and update tracking (used by check_page_widget_updates and kill_widget_if_page_inactive)
widget_update_checks = {}
widgets_updated = set()
_missing_widget_download_attempts = {}
# One background download per widget id (missing-app bootstrap + update check can both fire).
_widget_background_download_inflight = set()

# Environment resets for widgets are throttled: the widget loop retries a
# process-less widget every frame, so an unthrottled reset would spawn uv sync
# continuously on a permanently broken app.
WIDGET_ENVIRONMENT_RESET_INTERVAL_SECONDS = 30.0
WIDGET_ENVIRONMENT_RESET_MAX_ATTEMPTS = 3
_widget_environment_reset_last_attempt: dict[str, float] = {}
_widget_environment_reset_attempts: dict[str, int] = {}
_widget_environment_reset_reported: set[str] = set()

def process_widget_fields(widget_id: str, widget_fields_parameter: dict) -> dict:
    """Normalize inline image payloads without requiring per-widget config."""

    def normalize(value):
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                if key == "image" and isinstance(child, str) and len(child) > 500:
                    try:
                        file_data = base64.b64decode(child, validate=True)
                    except Exception as exc:
                        raise ValueError(f"invalid inline image for widget {widget_id}") from exc
                    with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
                        tmp_file.write(file_data)
                        result[key] = tmp_file.name
                else:
                    result[key] = normalize(child)
            return result
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    return normalize(copy.deepcopy(widget_fields_parameter or {}))


def _widget_metadata_from_download_info(widget_id: str, data: dict) -> dict:
    cover = str(data.get("main_cover") or data.get("cover") or "").strip()
    preview_urls = data.get("preview_urls") or data.get("preview") or []
    if not isinstance(preview_urls, list):
        preview_urls = []
    if cover and not preview_urls:
        preview_urls = [cover]
    return {
        "id": str(data.get("widget_id") or data.get("id") or widget_id),
        "type": "widget",
        "version": str(data.get("version") or ""),
        "name": str(data.get("widget_name") or data.get("name") or ""),
        "preview_urls": preview_urls,
        "download_url": str(data.get("widget_download_url") or ""),
        "download_md5": str(data.get("widget_download_md5") or ""),
    }


def check_and_update_widget_version(widget_id: str):
    """Return (needs_update: bool, download_info: dict or None)."""
    try:
        local_version = (
            str(read_app_metadata(widget_id).get("version") or "") or None
            if not app_venv_setup_failed(widget_id)
            else None
        )
        try:
            response = requests.get(
                "https://api.dartsnut.com/v1/mobile/widget/get-download-info",
                params={"id": widget_id, "version": local_version or ""},
                headers=build_api_headers(),
                timeout=(5, 30),
            )
            if response.status_code != 200:
                _log.warning(
                    "Failed to get download info for widget %s: HTTP %s",
                    widget_id,
                    response.status_code,
                )
                return (False, None)
            download_info = response.json().get("data")
            if download_info is None:
                return (False, None)
            metadata = _widget_metadata_from_download_info(widget_id, download_info)
            if metadata.get("id") != str(widget_id):
                _log.warning(
                    "Widget backend id mismatch requested=%s backend=%s",
                    widget_id,
                    metadata.get("id"),
                )
                return (False, None)
            api_version = metadata.get("version")
            if local_version is None:
                return (True, download_info)
            if api_version is None:
                return (False, None)
            if local_version != api_version:
                return (True, download_info)
            return (False, download_info)
        except Exception as e:
            _log.warning("Error fetching widget download info for %s: %s", widget_id, e)
            return (False, None)
    except Exception as e:
        _log.warning("Error checking widget version for %s: %s", widget_id, e)
        return (False, None)


def _download_app_once(widget_id: str, url: str, md5: str, download_info: dict | None = None) -> bool:
    """Single attempt: download and extract .tar.gz app; verify MD5."""
    try:
        os.makedirs("downloads", exist_ok=True)
        file_name = url.split("/")[-1]
        download_path = os.path.join("downloads", file_name)
        try:
            subprocess.run(
                ["wget", "--read-timeout=10", "-O", download_path, url], check=True
            )
        except subprocess.CalledProcessError:
            return False
        if not os.path.isfile(download_path):
            return False
        try:
            result = subprocess.run(
                ["md5sum", download_path], capture_output=True, text=True, check=True
            )
            if result.stdout.split()[0] != md5:
                os.remove(download_path)
                return False
        except subprocess.CalledProcessError:
            os.remove(download_path)
            return False
        try:
            widget_path = install_app_tarball(download_path, str(widget_id))
        except Exception:
            return False
        if isinstance(download_info, dict):
            write_app_metadata(widget_id, _widget_metadata_from_download_info(widget_id, download_info))
        if uses_scratch_engine(widget_path):
            # A replacement payload gets a fresh environment-reset budget.
            _widget_environment_reset_last_attempt.pop(widget_id, None)
            _widget_environment_reset_attempts.pop(widget_id, None)
            _widget_environment_reset_reported.discard(widget_id)
            return True  # Prepare the Scratch environment when the page opens.
        if not ensure_app_venv_after_extract(download_path, url=url, app_id=str(widget_id)):
            _log.warning("download_app: venv setup failed for url=%s", url)
            return False
        return True
    except Exception as e:
        _log.error("Error downloading app: %s", e)
        return False


def download_app(widget_id: str, url: str, md5: str, download_info: dict | None = None) -> bool:
    """Download and extract .tar.gz app; verify MD5. Retries on transient failure."""
    if not widget_id or not url.endswith(".tar.gz"):
        return False
    if isinstance(download_info, dict):
        metadata = _widget_metadata_from_download_info(widget_id, download_info)
        if metadata.get("id") != str(widget_id):
            return False
        if metadata.get("download_url") and metadata.get("download_url") != str(url):
            return False
        if metadata.get("download_md5") and metadata.get("download_md5") != str(md5):
            return False
    return bool(
        retry_with_backoff(
            lambda: _download_app_once(widget_id, url, md5, download_info=download_info),
            succeeded=bool,
            label=f"download {url}",
        )
    )


def _kill_widget_process(widget_entry: dict, widget_id: str, reason: str = "") -> None:
    """Kill widget process and clean up shared memory."""
    try:
        process = widget_entry.get("process")
        if process and process.poll() is None:
            _log.info(
                "widget: killing process id=%s%s",
                widget_id,
                f" ({reason})" if reason else "",
            )
            terminate_process_group(process.pid)
        shm = widget_entry.get("shm")
        if shm:
            try:
                shm.close()
                shm.unlink()
            except Exception as e:
                _log.warning("Error cleaning up shared memory for widget %s: %s", widget_id, e)
        widget_entry["process"] = None
        widget_entry["shm"] = None
        widget_entry["loading"] = False
    except Exception as e:
        _log.error("Error killing widget %s process: %s", widget_id, e)


def kill_widget_if_page_inactive(widget_id: str, get_context) -> None:
    """Called after widget update download. Kill process if page not active else mark for restart."""
    ctx = get_context()
    if ctx is None or ctx.state_str != "widget" or ctx.pages is None:
        return
    for page_idx, page in enumerate(ctx.pages):
        for widget_entry in page.get("widgets", []):
            w = widget_entry.get("widget")
            if w and w.get("id") == widget_id:
                if page_idx != ctx.page_index:
                    _kill_widget_process(
                        widget_entry, widget_id, "page not active, update complete"
                    )
                else:
                    widgets_updated.add(widget_id)
                    _log.info(
                        "widget: %s update complete (active page; restart on suspend)",
                        widget_id,
                    )
                return


def flush_deferred_widget_processes_on_leave_widget_mode(ctx: AppContext) -> None:
    """
    Kill processes for widgets whose app was replaced on disk while their page stayed
    visible (entries in ``widgets_updated``).

    Page rotation already kills deferred widgets on inactive pages; leaving widget mode
    (e.g. home to menu) must do the same for the active page, otherwise returning to the
    widget with the same ``page_index`` never restarts and the old binary keeps running.
    """
    pages = getattr(ctx, "pages", None) or []
    pending = set(widgets_updated)
    if not pending:
        return
    for page in pages:
        for widget_entry in page.get("widgets") or []:
            widget = widget_entry.get("widget")
            if not isinstance(widget, dict):
                continue
            widget_id = widget.get("id")
            if not widget_id or widget_id not in pending:
                continue
            _kill_widget_process(
                widget_entry,
                widget_id,
                "leaving widget mode, deferred update",
            )
    widgets_updated.difference_update(pending)


def download_widget_async(
    widget_id: str,
    url: str,
    md5: str,
    get_context=None,
    on_complete=None,
    download_info: dict | None = None,
) -> None:
    """Download widget in background; on success call kill_widget_if_page_inactive."""
    if widget_id in _widget_background_download_inflight:
        _log.debug(
            "widget: background download already in progress id=%s (skipped duplicate)",
            widget_id,
        )
        return
    _widget_background_download_inflight.add(widget_id)

    def worker():
        try:
            _log.info("widget: background download started id=%s", widget_id)
            if download_app(widget_id, url, md5, download_info=download_info):
                _log.info("widget: background download finished id=%s", widget_id)
                if get_context is not None:
                    kill_widget_if_page_inactive(widget_id, get_context)
            else:
                _log.warning("widget: background download failed id=%s", widget_id)
        except Exception as e:
            _log.error("widget: background download error id=%s: %s", widget_id, e)
        finally:
            _widget_background_download_inflight.discard(widget_id)
            if on_complete is not None:
                try:
                    on_complete()
                except Exception:
                    pass

    threading.Thread(target=worker, daemon=True).start()


def _request_missing_widget_download(widget_id: str, *, force: bool = False) -> None:
    """Ensure missing widget app download is attempted in background with throttling."""
    if not widget_id or widget_id == "0":
        return
    if os.path.isdir(os.path.join(os.getcwd(), "apps", widget_id)):
        return
    now = time.time()
    last_attempt = _missing_widget_download_attempts.get(widget_id, 0.0)
    if not force and (now - last_attempt) < 30:
        return
    _missing_widget_download_attempts[widget_id] = now

    try:
        needs_update, download_info = check_and_update_widget_version(widget_id)
    except Exception as e:
        _log.warning("widget: missing-widget download check failed id=%s: %s", widget_id, e)
        return

    if not needs_update or not isinstance(download_info, dict):
        return

    url = download_info.get("widget_download_url")
    md5 = download_info.get("widget_download_md5")
    if not url or not md5:
        return

    download_widget_async(widget_id, url, md5, get_context=None, download_info=download_info)


def restart_widget_process(
    widget_entry: dict, page: dict, widget_index: int
) -> None:
    """Restart a widget process (e.g. after update)."""
    _start_installed_widget(widget_entry, page, widget_index)


def _start_installed_widget(
    widget_entry: dict, page: dict, widget_index: int, *, force_download: bool = False
) -> None:
    widget = widget_entry.get("widget")
    if not widget:
        return
    widget_id = widget.get("id")
    if widget_id == "0":
        return
    widget_path = app_dir(widget_id)
    if not os.path.isdir(widget_path):
        _request_missing_widget_download(widget_id, force=force_download)
        return
    scratch = is_scratch_payload(widget_path)
    metadata = read_app_metadata(widget_id) if scratch else resolve_app_metadata(widget_id)
    if metadata.get("type") != "widget" or (scratch and metadata.get("id") != widget_id):
        _log.error("widget: refusing launch %s: missing or invalid widget sidecar", widget_id)
        return
    # Reset a stale environment in the background instead of skipping: the next
    # render pass relaunches once it is ready. Throttled because the widget loop
    # retries a process-less widget every frame.
    if not app_venv_ready(widget_id):
        if not scratch or not force_download:  # Page construction also visits inactive pages.
            _request_widget_environment_reset(widget_id)
        return
    if widget_entry.get("shm") is not None:
        _kill_widget_process(widget_entry, widget_id, "restarting")
    shm = None
    try:
        x0, y0, x1, y1 = widget["position"]
        width, height = x1 - x0 + 1, y1 - y0 + 1
        shm_name = f"widget_{page['uuid']}_{widget_index}_shm"
        args = [
            "--shm", shm_name,
            "--data-store", get_user_data_store_path(widget_id),
        ]
        if scratch:
            scratch_project = find_project_file(widget_path)
            command = app_python_command(
                widget_id, "-I", "main.py", "--sb3", scratch_project,
                "--widget-size", str(width), str(height), *args,
            )
        else:
            fields = process_widget_fields(widget_id, widget["fields"])
            command = app_python_command(widget_id, "main.py", "--params", json.dumps(fields), *args)
        try:
            existing = shared_memory.SharedMemory(name=shm_name)
            existing.close()
            existing.unlink()
        except FileNotFoundError:
            pass
        shm = shared_memory.SharedMemory(name=shm_name, create=True, size=1 + width * height * 3)
        shm.buf[0] = 1
        process = subprocess.Popen(
            command,
            cwd=widget_path,
            **subprocess_launch_kwargs(),
        )
        widget_entry["process"] = process
        widget_entry["shm"] = shm
        widget_entry["loading"] = True
        widget_entry["has_small_widget"] = None
        _log.info("widget: started process id=%s pid=%s", widget_id, process.pid)
    except Exception as e:
        if shm is not None:
            shm.close()
            shm.unlink()
        _log.error("Error starting widget %s: %s", widget_id, e)


def _normalize_pages_list(pages_in: list) -> list[dict]:
    """Match MachineStateService.set_pages widget-list normalization."""
    normalized: list[dict] = []
    for page in pages_in or []:
        if not isinstance(page, dict):
            continue
        page_copy = dict(page)
        widgets = page_copy.get("widgets")
        if not isinstance(widgets, list):
            page_copy["widgets"] = []
        normalized.append(page_copy)
    return normalized


def _widget_config_fingerprint(widget: dict) -> str:
    return json.dumps(
        {
            "id": widget.get("id"),
            "position": widget.get("position"),
            "fields": widget.get("fields"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def try_soft_apply_remote_supabase_pages(ctx: AppContext, new_pages: list) -> bool:
    """
    After conf.json was written from a Supabase pages snapshot, patch ctx.pages so
    the main loop can skip reload_pages when safe.

    Returns True to skip full soft reload when:
    - UI is in widget mode (a page may be visible).
    - Content page UUIDs match the snapshot in the same order (synthetic ``0`` tail ignored).
    - Per-widget ``id`` / ``position`` / Python app ``fields`` changes kill stale processes;
      active page's changed widgets are restarted immediately.
    """
    if ctx.state_str != "widget" or not ctx.pages:
        return False

    normalized = _normalize_pages_list(new_pages)
    by_uuid = {p["uuid"]: p for p in normalized if isinstance(p, dict) and p.get("uuid")}

    content_uuids_rt = [p.get("uuid") for p in ctx.pages if p.get("uuid") != "0"]
    content_uuids_new = [p.get("uuid") for p in normalized if p.get("uuid")]
    if content_uuids_rt != content_uuids_new:
        return False

    pi = ctx.page_index
    if pi < 0 or pi >= len(ctx.pages):
        return False

    try:
        for page in ctx.pages:
            pu = page.get("uuid")
            if not pu or pu == "0":
                continue
            new_cfg = by_uuid.get(pu)
            if new_cfg is None:
                return False
            old_entries = page.get("widgets") or []
            new_cfgs = new_cfg.get("widgets") or []
            if len(old_entries) != len(new_cfgs):
                return False
            for we in old_entries:
                if not isinstance(we.get("widget"), dict):
                    return False

        for page_idx, page in enumerate(ctx.pages):
            pu = page.get("uuid")
            if not pu or pu == "0":
                continue
            new_cfg = by_uuid[pu]
            for key in ("duration", "title", "combination"):
                if key in new_cfg:
                    page[key] = new_cfg[key]
            if "enabled" in new_cfg:
                page["enabled"] = bool(new_cfg.get("enabled", True))

            old_entries = page.get("widgets") or []
            new_cfgs = new_cfg.get("widgets") or []
            for j, new_w in enumerate(new_cfgs):
                if not isinstance(new_w, dict):
                    return False
                widget_entry = old_entries[j]
                inner = widget_entry["widget"]
                if _widget_config_fingerprint(inner) == _widget_config_fingerprint(new_w):
                    continue
                old_id = str(inner.get("id") or "")
                if (inner.get("id") == new_w.get("id") and inner.get("position") == new_w.get("position")
                        and old_id and old_id != "0" and is_scratch_payload(app_dir(old_id))):
                    widget_entry["widget"] = copy.deepcopy(new_w)
                    continue
                _kill_widget_process(
                    widget_entry, old_id, "supabase pages widget config change"
                )
                widget_entry["widget"] = copy.deepcopy(new_w)
                if page_idx == pi:
                    restart_widget_process(widget_entry, page, j)
    except Exception as e:
        _log.warning(
            "supabase pages soft apply failed; falling back to full reload: %s", e
        )
        return False

    _log.info("supabase pages: soft-applied in widget mode (skipped reload_pages)")
    return True


def check_page_widget_updates(page: dict, get_context) -> None:
    """Check widgets on page for updates (throttled); start background download if needed."""
    current_time = time.time()
    check_interval = 3600
    for widget_entry in page["widgets"]:
        widget = widget_entry.get("widget")
        if widget is None:
            continue
        widget_id = widget.get("id")
        if widget_id is None or widget_id == "0":
            continue
        last_check = widget_update_checks.get(widget_id, 0)
        if current_time - last_check <= check_interval:
            continue
        try:
            needs_update, download_info = check_and_update_widget_version(widget_id)
            widget_update_checks[widget_id] = current_time
            if needs_update and download_info is not None:
                url = download_info.get("widget_download_url")
                md5 = download_info.get("widget_download_md5")
                if url and md5:
                    download_widget_async(widget_id, url, md5, get_context, download_info=download_info)
        except Exception as e:
            _log.warning("Error checking widget version for %s: %s", widget_id, e)


def _request_widget_environment_reset(widget_id: str) -> bool:
    """Reset a widget environment at most once per window, capped per boot.

    The widget loop retries a process-less widget every frame, so unthrottled
    resets would spawn uv sync 30 times a second and hammer the SD card on a
    permanently broken app.
    """
    if not widget_id or widget_id == "0":
        return False
    attempts = _widget_environment_reset_attempts.get(widget_id, 0)
    if attempts >= WIDGET_ENVIRONMENT_RESET_MAX_ATTEMPTS:
        return False
    now = time.time()
    last_attempt = _widget_environment_reset_last_attempt.get(widget_id)
    if (
        last_attempt is not None
        and now - last_attempt < WIDGET_ENVIRONMENT_RESET_INTERVAL_SECONDS
    ):
        return False
    _widget_environment_reset_last_attempt[widget_id] = now
    _widget_environment_reset_attempts[widget_id] = attempts + 1

    token: list = [None]

    def on_start() -> None:
        _log.info("widget: resetting environment widget_id=%s", widget_id)
        token[0] = show_snackbar(SETTING_UP_ENVIRONMENT_MESSAGE, persistent=True)

    def on_done(success: bool) -> None:
        dismiss_snackbar(token[0])
        if success:
            _widget_environment_reset_last_attempt.pop(widget_id, None)
            _widget_environment_reset_attempts.pop(widget_id, None)
            _widget_environment_reset_reported.discard(widget_id)
            return
        _log.warning("widget: environment reset failed widget_id=%s", widget_id)
        # One snackbar per widget per boot keeps a broken app from spamming
        # the screen on every page visit.
        if widget_id not in _widget_environment_reset_reported:
            _widget_environment_reset_reported.add(widget_id)
            show_snackbar(FAILED_TO_RESET_ENVIRONMENT_MESSAGE, error=True)
    return reset_app_environment_async(widget_id, on_start=on_start, on_done=on_done)


def start_page_process(page: dict) -> dict:
    """Start all widget processes for a page; return page dict with widgets and framebuffer or None."""
    widgets = []
    for widget_index in range(len(page["widgets"])):
        widget = page["widgets"][widget_index]
        if widget["id"] == "0":
            fallback_entry = {
                "process": None,
                "shm": None,
                "widget": widget,
                "loading": False,
                "has_small_widget": None,
            }
            page_uuid = page["uuid"]
            shm_name = f"widget_{page_uuid}_{widget_index}_shm"
            shm_size = (widget["position"][2] - widget["position"][0] + 1) * (
                widget["position"][3] - widget["position"][1] + 1
            ) * 3 + 1
            try:
                existing = shared_memory.SharedMemory(name=shm_name)
                existing.close()
                shared_memory.SharedMemory(name=shm_name).unlink()
            except (FileNotFoundError, FileExistsError):
                pass
            try:
                shm = shared_memory.SharedMemory(name=shm_name, create=True, size=shm_size)
                shm.buf[0] = 1
                command = uv_run_script_command("default.py")
                command.extend(["--params", "{}", "--shm", shm_name])
                command.extend(["--data-store", get_user_data_store_path("0")])
                process = subprocess.Popen(
                    command, cwd=repo_root(), **subprocess_launch_kwargs()
                )
                widgets.append(
                    {
                        "process": process,
                        "shm": shm,
                        "widget": widget,
                        "loading": True,
                        "has_small_widget": None,
                    }
                )
            except Exception as e:
                _log.error("Error starting default widget: %s", e)
                widgets.append(fallback_entry)
            continue
        widget_entry = {
            "process": None,
            "shm": None,
            "widget": widget,
            "loading": False,
            "has_small_widget": None,
        }
        _start_installed_widget(widget_entry, page, widget_index, force_download=True)
        widgets.append(widget_entry)
    img = Image.new("RGB", (128, 160), (0, 0, 0))
    for w in widgets:
        try:
            proc = w.get("process")
            if proc is None:
                continue
            signal_process_group(proc.pid, signal.SIGSTOP)
        except Exception as e:
            _log.warning("Error pausing widget process: %s", e)
    return {
        "widgets": widgets,
        "duration": page["duration"],
        "uuid": page["uuid"],
        "framebuffer": bytearray(img.tobytes()),
        "enabled": page.get("enabled", True),
    }


def init_pages(config: dict) -> list:
    """Initialize pages from config and add default widget page."""
    pages = []
    for page in config.get("pages", []):
        pp = start_page_process(page)
        if pp is not None:
            pages.append(pp)
    default = start_page_process(
        {
            "uuid": "0",
            "title": "default widget",
            "duration": "60",
            "combination": "0",
            "enabled": True,
            "widgets": [
                {"id": "0", "position": [0, 0, 127, 159], "fields": {}}
            ],
        }
    )
    if default:
        pages.append(default)
    return pages


def term_widget_processes(pages: list) -> None:
    """Terminate all widget processes and clear pages."""
    if pages is None:
        return
    for page in pages:
        for widget in page.get("widgets", []):
            try:
                p = widget.get("process")
                if p and p.poll() is None:
                    terminate_process_group(p.pid)
                shm = widget.get("shm")
                if shm:
                    shm.close()
                    shm.unlink()
                widget.clear()
            except Exception as e:
                _log.warning("Error terminating widget: %s", e)
        page.clear()
    pages.clear()
