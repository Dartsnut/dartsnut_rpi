from base64 import b64encode, b64decode
import json
import logging
import os
import shutil
import hashlib
import requests
import threading
import uuid
from python_websocket.error_handler import (
    ErrorCode,
    handle_exception,
    handle_file_not_found,
    handle_directory_not_found,
    create_error_response,
)

from machine_state_service import get_machine_state_service
from core.app_env import ensure_app_venv, install_app_tarball
from core.app_metadata import read_app_metadata, resolve_app_metadata, write_app_metadata
from runtime.api_token_store import build_api_headers

_log = logging.getLogger(__name__)

APPS_DIR = "apps"  # Update this to your desired save directory
DOWNLOAD_DIR = "downloads"

# In-memory store for download progress keyed by game_id
DOWNLOAD_PROGRESS = {}

_DOWNLOAD_ACTIVE_STATUSES = ("pending", "initializing", "downloading", "extracting")
# (url, md5) in progress for both sync download_app and async game downloads (by url or resolved in worker)
_DOWNLOAD_KEYS_IN_FLIGHT = set()
_DOWNLOAD_KEYS_LOCK = threading.Lock()
_DOWNLOAD_CANCEL_REQUESTED = set()

_MISSING = object()


def _apps_path(*parts):
    return os.path.join(os.getcwd(), APPS_DIR, *parts)


def _normalize_relative_path(path_value):
    if os.path.isabs(path_value):
        return path_value.lstrip("/")
    return path_value


def _not_found_progress_entry(game_id):
    return {
        "game_id": game_id,
        "progress": 0,
        "status": "not_found",
        "error": None,
    }


def _is_game_download_active(game_id):
    """Return True if a download for game_id is currently active (pending/initializing/downloading/extracting)."""
    entry = DOWNLOAD_PROGRESS.get(game_id)
    return entry is not None and entry.get("status") in _DOWNLOAD_ACTIVE_STATUSES


def _game_metadata_from_download_info(game_id, data):
    cover = str(data.get("main_cover") or data.get("cover") or "").strip()
    preview_urls = data.get("preview_urls") or data.get("preview") or []
    if not isinstance(preview_urls, list):
        preview_urls = []
    if cover and not preview_urls:
        preview_urls = [cover]
    return {
        "id": str(data.get("game_id") or data.get("id") or game_id),
        "type": "game",
        "version": str(data.get("version") or ""),
        "name": str(data.get("game_name") or data.get("name") or ""),
        "preview_urls": preview_urls,
        "download_url": str(data.get("game_download_url") or ""),
        "download_md5": str(data.get("game_download_md5") or ""),
    }


def _fetch_game_download_info(game_id):
    local_version = str(read_app_metadata(game_id).get("version") or "")
    response = requests.get(
        "https://api.dartsnut.com/v1/mobile/game/get-download-info",
        params={"id": game_id, "version": local_version},
        headers=build_api_headers(),
    )
    if response.status_code != 200:
        return None, f"Failed to get download info: {response.status_code}"
    data = response.json().get("data")
    if not data:
        return None, "Download info missing in response"
    metadata = _game_metadata_from_download_info(game_id, data)
    if metadata.get("id") != str(game_id):
        return None, "Backend game id mismatch"
    return metadata, None


def _set_download_progress(
    game_id, progress=None, status=None, error=None, version=_MISSING
):
    """
    Internal helper to update progress information for a given game_id.
    """
    entry = DOWNLOAD_PROGRESS.get(
        game_id,
        {
            "game_id": game_id,
            "progress": 0,
            "status": "pending",
            "error": None,
        },
    )

    if progress is not None:
        # Clamp progress to [0, 100]
        entry["progress"] = max(0, min(100, int(progress)))
    if status is not None:
        entry["status"] = status
    # Allow explicitly clearing error by passing error=""
    if error is not None:
        entry["error"] = error
    if version is not _MISSING:
        entry["version"] = version

    DOWNLOAD_PROGRESS[game_id] = entry


def _is_download_cancel_requested(game_id):
    return game_id in _DOWNLOAD_CANCEL_REQUESTED


def _default_widget_position(size) -> list[int] | None:
    try:
        key = (int(size[0]), int(size[1]))
    except (IndexError, TypeError, ValueError):
        return None
    return {
        (128, 128): [0, 0, 127, 127],
        (64, 32): [0, 128, 63, 159],
        (128, 64): [0, 0, 127, 63],
    }.get(key)


def _maybe_add_sideloaded_widget_page(app_id: str) -> None:
    """Add newly uploaded widget to a default page based on conf.json size."""
    app_path = _apps_path(app_id)
    if not os.path.isdir(app_path) or not os.path.isfile(os.path.join(app_path, "main.py")):
        return
    metadata = resolve_app_metadata(app_id)
    if metadata.get("type") != "widget":
        return
    conf_path = os.path.join(app_path, "conf.json")
    try:
        with open(conf_path, encoding="utf-8") as f:
            conf = json.load(f)
        size = conf.get("size")
        if not isinstance(size, list) or len(size) != 2:
            return
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return

    position = _default_widget_position(size)
    if position is None:
        _log.warning("sideload widget %s has unsupported size=%s", app_id, size)
        return

    service = get_machine_state_service()
    if service is None:
        return
    try:
        root_conf_path = _apps_path("conf.json")
        with open(root_conf_path, encoding="utf-8") as f:
            root_conf = json.load(f)
        pages = root_conf.get("pages") if isinstance(root_conf, dict) else None
        if not isinstance(pages, list):
            pages = []
        for page in pages:
            for widget in page.get("widgets", []) if isinstance(page, dict) else []:
                if isinstance(widget, dict) and widget.get("id") == app_id:
                    return
        pages.append(
            {
                "uuid": str(uuid.uuid4()),
                "title": str(conf.get("name") or metadata.get("name") or app_id),
                "duration": "60",
                "combination": "0",
                "enabled": True,
                "widgets": [{"id": app_id, "position": position, "fields": {}}],
            }
        )
        service.set_pages(pages)
        _log.info("sideload widget %s added at default position=%s", app_id, position)
    except Exception as exc:
        _log.warning("sideload widget %s page setup failed: %s", app_id, exc)


def _mark_download_canceled(game_id):
    _set_download_progress(game_id, status="canceled", error=None)
    _DOWNLOAD_CANCEL_REQUESTED.discard(game_id)


def cancel_game_download(game_id):
    if not game_id:
        return
    gid = str(game_id)
    _DOWNLOAD_CANCEL_REQUESTED.add(gid)
    if not _is_game_download_active(gid):
        _mark_download_canceled(gid)


def get_download_progress(game_id):
    """
    Public helper used by websocket_server.py to expose current progress.
    Accepts either a single game_id (string) or a list of game_ids.
    Returns a dictionary with progress information for all requested game_ids.
    """
    # Handle list of game_ids
    if isinstance(game_id, list):
        progresses = {}
        for gid in game_id:
            entry = DOWNLOAD_PROGRESS.get(gid)
            if not entry:
                progresses[gid] = _not_found_progress_entry(gid)
            else:
                progresses[gid] = dict(entry)

        return {
            "action": "get_download_progress",
            "progresses": progresses,
        }

    # Handle single game_id (backward compatibility)
    entry = DOWNLOAD_PROGRESS.get(game_id)
    if not entry:
        return {"action": "get_download_progress", **_not_found_progress_entry(game_id)}

    result = dict(entry)
    result["action"] = "get_download_progress"
    return result


def receive_file(websocket, data):
    try:
        file_name = data.get("file_name")
        file_data_base64 = data.get("file_data")

        if not file_name or not file_data_base64:
            return create_error_response(
                "send_file",
                ErrorCode.MISSING_PARAMETER,
                "Required file information is missing",
                file_name=file_name,
            )

        file_name = _normalize_relative_path(file_name)
        full_save_path = _apps_path(file_name)

        # Decode the Base64 file data
        try:
            file_data = b64decode(file_data_base64)
        except Exception as e:
            return create_error_response(
                "send_file",
                ErrorCode.INVALID_INPUT,
                "The file data format is invalid",
                file_name=file_name,
            )

        # Save the file locally
        with open(full_save_path, "wb") as file:
            file.write(file_data)

        parts = file_name.replace("\\", "/").split("/")
        if len(parts) >= 2 and parts[0] not in ("", ".", ".."):
            _maybe_add_sideloaded_widget_page(parts[0])

        # If we just wrote the root apps/conf.json, let MachineStateService own pages
        # and ensure timestamp + remote sync happen through the service.
        try:
            svc = get_machine_state_service()
            if (
                svc is not None
                and os.path.normpath(full_save_path) == os.path.normpath(_apps_path("conf.json"))
            ):
                with open(full_save_path, "r") as f:
                    conf = json.load(f)
                pages = conf.get("pages", [])
                if isinstance(pages, list):
                    svc.set_pages(pages)
        except Exception as e:
            _log.error("Error syncing pages after conf.json upload: %s", e)

        return {"action": "send_file", "file_name": file_name, "message": "Success"}
    except PermissionError:
        return handle_exception(
            "send_file",
            PermissionError(),
            "Failed to save file",
            file_name=data.get("file_name"),
        )
    except Exception as e:
        return handle_exception(
            "send_file", e, "Failed to receive file", file_name=data.get("file_name")
        )


def send_file(websocket, data):
    try:
        file_name = data.get("file_name")
        full_file_path = _apps_path(file_name)

        if not os.path.isfile(full_file_path):
            return handle_file_not_found("get_file", file_name)

        with open(full_file_path, "rb") as file:
            file_data = file.read()
            file_data_base64 = b64encode(file_data).decode("utf-8")

        return {
            "action": "get_file",
            "file_name": file_name,
            "file_data": file_data_base64,
        }
    except PermissionError:
        return handle_exception(
            "get_file",
            PermissionError(),
            "Failed to read file",
            file_name=data.get("file_name"),
        )
    except Exception as e:
        return handle_exception(
            "get_file", e, "Failed to send file", file_name=data.get("file_name")
        )


def get_file_md5(websocket, file_name):
    full_file_path = _apps_path(file_name)

    if not os.path.isfile(full_file_path):
        return handle_file_not_found("get_file_md5", file_name)

    try:
        # Calculate the MD5 hash of the file
        md5_hash = hashlib.md5()
        with open(full_file_path, "rb") as file:
            for chunk in iter(lambda: file.read(4096), b""):
                md5_hash.update(chunk)
        file_md5 = md5_hash.hexdigest()

        return {"action": "get_file_md5", "file_name": file_name, "md5": file_md5}
    except PermissionError:
        return handle_exception(
            "get_file_md5",
            PermissionError(),
            "Failed to read file for MD5 calculation",
            file_name=file_name,
        )
    except Exception as e:
        return handle_exception(
            "get_file_md5", e, "Failed to calculate MD5", file_name=file_name
        )


def remove_directory(websocket, dir_name):
    dir_name = _normalize_relative_path(dir_name)

    full_dir_path = _apps_path(dir_name)

    if not os.path.isdir(full_dir_path):
        return handle_directory_not_found("remove_directory", dir_name)

    try:
        # Remove the directory and its contents
        shutil.rmtree(full_dir_path)
        # Clear download progress for this game_id (directory name)
        DOWNLOAD_PROGRESS.pop(dir_name, None)
        # Return success message
        return {
            "action": "remove_directory",
            "directory": dir_name,
            "message": "Success",
        }
    except PermissionError:
        return handle_exception(
            "remove_directory",
            PermissionError(),
            "Failed to remove directory",
            directory=dir_name,
        )
    except Exception as e:
        return handle_exception(
            "remove_directory", e, "Failed to remove directory", directory=dir_name
        )


def create_directory(websocket, dir_name):
    dir_name = _normalize_relative_path(dir_name)

    full_dir_path = _apps_path(dir_name)

    if os.path.exists(full_dir_path):
        return create_error_response(
            "create_directory",
            ErrorCode.DIRECTORY_ALREADY_EXISTS,
            "The directory already exists",
            directory=dir_name,
        )

    try:
        # Create the directory
        os.makedirs(full_dir_path)
        return {
            "action": "create_directory",
            "directory": dir_name,
            "message": "Success",
        }
    except PermissionError:
        return handle_exception(
            "create_directory",
            PermissionError(),
            "Failed to create directory",
            directory=dir_name,
        )
    except Exception as e:
        return handle_exception(
            "create_directory", e, "Failed to create directory", directory=dir_name
        )


def get_file_list(directory):
    try:
        # List all files in the specified directory
        directory = _normalize_relative_path(directory)
        full_dir_path = _apps_path(directory)
        if not os.path.isdir(full_dir_path):
            return handle_directory_not_found("list_files", directory)
        return {
            "action": "list_files",
            "directory": directory,
            "file_list": os.listdir(full_dir_path),
        }
    except PermissionError:
        return handle_exception(
            "list_files", PermissionError(), "Failed to list files", directory=directory
        )
    except Exception as e:
        return handle_exception(
            "list_files", e, "Failed to list files", directory=directory
        )


def download_app(url, md5, game_id=None):
    if not game_id or not url or not md5:
        return create_error_response(
            "download_app",
            ErrorCode.MISSING_PARAMETER,
            "Required information is missing",
            game_id=game_id,
        )

    key = (str(url or ""), str(md5 or ""))
    with _DOWNLOAD_KEYS_LOCK:
        if key in _DOWNLOAD_KEYS_IN_FLIGHT:
            return create_error_response(
                "download_app",
                ErrorCode.DOWNLOAD_ALREADY_IN_PROGRESS,
                "A download for this url and checksum is already in progress",
                url=url,
            )
        _DOWNLOAD_KEYS_IN_FLIGHT.add(key)
    try:
        if not url.endswith(".tar.gz"):
            return create_error_response(
                "download_app",
                ErrorCode.INVALID_FILE_TYPE,
                "This file type is not supported. Only .tar.gz files are supported",
                url=url,
            )

        metadata, error = _fetch_game_download_info(game_id)
        if error:
            return create_error_response(
                "download_app",
                ErrorCode.INVALID_INPUT,
                error,
                game_id=game_id,
            )
        if metadata.get("download_url") != str(url) or metadata.get("download_md5") != str(md5):
            return create_error_response(
                "download_app",
                ErrorCode.INVALID_INPUT,
                "Download info does not match backend metadata",
                game_id=game_id,
                url=url,
            )

        # Ensure the download directory exists
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        file_name = url.split("/")[-1]
        download_path = os.path.join(DOWNLOAD_DIR, file_name)

        # Download the file using system console (wget)
        wget_result = os.system(f"wget -O '{download_path}' '{url}'")
        if wget_result != 0:
            return create_error_response(
                "download_app",
                ErrorCode.DOWNLOAD_FAILED,
                "Unable to download the file",
                url=url,
            )

        # Check if file exists after download
        if not os.path.isfile(download_path):
            return create_error_response(
                "download_app",
                ErrorCode.DOWNLOAD_FAILED,
                "Unable to download the file",
                url=url,
            )

        # Check MD5 using system console
        md5_check_cmd = f"md5sum '{download_path}' | awk '{{print $1}}'"
        downloaded_md5_console = os.popen(md5_check_cmd).read().strip()
        if downloaded_md5_console != md5:
            if os.path.isfile(download_path):
                os.remove(download_path)
            return create_error_response(
                "download_app",
                ErrorCode.MD5_MISMATCH,
                "File integrity check failed. The downloaded file may be corrupted",
                url=url,
            )

        try:
            install_app_tarball(download_path, str(game_id))
        except Exception:
            if os.path.isfile(download_path):
                os.remove(download_path)
            return create_error_response(
                "download_app",
                ErrorCode.FILE_EXTRACTION_ERROR,
                "Unable to extract the downloaded file",
                url=url,
            )

        if os.path.isfile(download_path):
            os.remove(download_path)

        write_app_metadata(str(game_id), metadata)
        if not ensure_app_venv(str(game_id), defer_scratch=True):
            return create_error_response(
                "download_app",
                ErrorCode.COMMAND_FAILED,
                "Virtualenv setup failed",
                game_id=game_id,
                url=url,
            )

        return {"action": "download_app", "game_id": game_id, "url": url, "message": "Success"}
    except Exception as e:
        return handle_exception("download_app", e, "Download failed", url=url)
    finally:
        with _DOWNLOAD_KEYS_LOCK:
            _DOWNLOAD_KEYS_IN_FLIGHT.discard(key)


def _download_game_worker(game_id):
    """
    Background worker to download and extract a game by game_id with progress updates.
    """
    download_path = None
    try:
        if _is_download_cancel_requested(game_id):
            _mark_download_canceled(game_id)
            return
        _set_download_progress(game_id, progress=0, status="initializing", error=None)

        metadata, error = _fetch_game_download_info(game_id)
        if error:
            _set_download_progress(game_id, status="error", error=error)
            return

        game_download_url = metadata.get("download_url")
        game_download_md5 = metadata.get("download_md5")

        if not game_download_url or not game_download_md5:
            _set_download_progress(
                game_id,
                status="error",
                error="Download URL or MD5 missing",
            )
            return

        if not game_download_url.endswith(".tar.gz"):
            _set_download_progress(
                game_id,
                status="error",
                error="File type not support",
            )
            return

        key = (str(game_download_url), str(game_download_md5))
        with _DOWNLOAD_KEYS_LOCK:
            if key in _DOWNLOAD_KEYS_IN_FLIGHT:
                _set_download_progress(
                    game_id,
                    status="error",
                    error="A download for this url and checksum is already in progress",
                )
                return
            _DOWNLOAD_KEYS_IN_FLIGHT.add(key)

        try:
            if _is_download_cancel_requested(game_id):
                _mark_download_canceled(game_id)
                return
            # Ensure the download directory exists
            os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            file_name = game_download_url.split("/")[-1]
            download_path = os.path.join(DOWNLOAD_DIR, file_name)

            # Stream download with progress and MD5 calculation
            _set_download_progress(game_id, progress=0, status="downloading")
            with requests.get(game_download_url, stream=True) as r:
                if r.status_code != 200:
                    _set_download_progress(
                        game_id,
                        status="error",
                        error=f"Download failed with status {r.status_code}",
                    )
                    return

                total_length = r.headers.get("Content-Length")
                total_length = int(total_length) if total_length is not None else None

                hash_md5 = hashlib.md5()
                downloaded = 0
                chunk_size = 8192

                with open(download_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=chunk_size):
                        if _is_download_cancel_requested(game_id):
                            _mark_download_canceled(game_id)
                            return
                        if not chunk:
                            continue
                        f.write(chunk)
                        hash_md5.update(chunk)
                        downloaded += len(chunk)

                        if total_length:
                            progress = int(downloaded * 100 / total_length)
                            # Avoid prematurely reporting 100% until post-processing is done
                            if progress >= 100:
                                progress = 99
                            _set_download_progress(
                                game_id, progress=progress, status="downloading"
                            )

            # Verify MD5
            downloaded_md5 = hash_md5.hexdigest()
            if _is_download_cancel_requested(game_id):
                _mark_download_canceled(game_id)
                return
            if downloaded_md5 != game_download_md5:
                if download_path and os.path.isfile(download_path):
                    os.remove(download_path)
                _set_download_progress(
                    game_id,
                    status="error",
                    error="MD5 mismatch",
                )
                return

            # Extract tar.gz into apps/<game_id>, independent of archive naming.
            if _is_download_cancel_requested(game_id):
                _mark_download_canceled(game_id)
                return
            try:
                install_app_tarball(download_path, str(game_id))
            except Exception as e:
                _set_download_progress(
                    game_id,
                    status="error",
                    error=f"Extraction failed: {str(e)}",
                )
                return
            finally:
                if download_path and os.path.isfile(download_path):
                    os.remove(download_path)

            write_app_metadata(game_id, metadata)
            if not ensure_app_venv(game_id, defer_scratch=True):
                _set_download_progress(
                    game_id,
                    status="error",
                    error="Virtualenv setup failed",
                )
                return

            version = metadata.get("version")
            _set_download_progress(
                game_id, progress=100, status="completed", error=None, version=version
            )
        finally:
            with _DOWNLOAD_KEYS_LOCK:
                _DOWNLOAD_KEYS_IN_FLIGHT.discard(key)
    except Exception as e:
        # Best-effort cleanup
        try:
            if download_path and os.path.isfile(download_path):
                os.remove(download_path)
        except Exception:
            pass

        _set_download_progress(
            game_id,
            status="error",
            error=str(e),
        )


def _download_game_worker_with_url(game_id, url, md5):
    """
    Background worker to download and extract a game using provided url and md5 with progress updates.
    """
    download_path = None
    try:
        if _is_download_cancel_requested(game_id):
            _mark_download_canceled(game_id)
            return
        _set_download_progress(game_id, progress=0, status="initializing", error=None)

        if not url or not md5:
            _set_download_progress(
                game_id,
                status="error",
                error="Download URL or MD5 missing",
            )
            return

        if not url.endswith(".tar.gz"):
            _set_download_progress(
                game_id,
                status="error",
                error="File type not support",
            )
            return

        metadata, error = _fetch_game_download_info(game_id)
        if error:
            _set_download_progress(game_id, status="error", error=error)
            return
        if metadata.get("download_url") != str(url) or metadata.get("download_md5") != str(md5):
            _set_download_progress(
                game_id,
                status="error",
                error="Download info does not match backend metadata",
            )
            return

        # Ensure the download directory exists
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        file_name = url.split("/")[-1]
        download_path = os.path.join(DOWNLOAD_DIR, file_name)

        # Stream download with progress and MD5 calculation
        _set_download_progress(game_id, progress=0, status="downloading")
        with requests.get(url, stream=True) as r:
            if r.status_code != 200:
                _set_download_progress(
                    game_id,
                    status="error",
                    error=f"Download failed with status {r.status_code}",
                )
                return

            total_length = r.headers.get("Content-Length")
            total_length = int(total_length) if total_length is not None else None

            hash_md5 = hashlib.md5()
            downloaded = 0
            chunk_size = 8192

            with open(download_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=chunk_size):
                    if _is_download_cancel_requested(game_id):
                        _mark_download_canceled(game_id)
                        return
                    if not chunk:
                        continue
                    f.write(chunk)
                    hash_md5.update(chunk)
                    downloaded += len(chunk)

                    if total_length:
                        progress = int(downloaded * 100 / total_length)
                        # Avoid prematurely reporting 100% until post-processing is done
                        if progress >= 100:
                            progress = 99
                        _set_download_progress(
                            game_id, progress=progress, status="downloading"
                        )

        # Verify MD5
        downloaded_md5 = hash_md5.hexdigest()
        if _is_download_cancel_requested(game_id):
            _mark_download_canceled(game_id)
            return
        if downloaded_md5 != md5:
            if download_path and os.path.isfile(download_path):
                os.remove(download_path)
            _set_download_progress(
                game_id,
                status="error",
                error="MD5 mismatch",
            )
            return

        # Extract tar.gz into apps/<game_id>, independent of archive naming.
        if _is_download_cancel_requested(game_id):
            _mark_download_canceled(game_id)
            return
        try:
            install_app_tarball(download_path, str(game_id))
        except Exception as e:
            _set_download_progress(
                game_id,
                status="error",
                error=f"Extraction failed: {str(e)}",
            )
            return
        finally:
            if download_path and os.path.isfile(download_path):
                os.remove(download_path)

        write_app_metadata(game_id, metadata)
        if not ensure_app_venv(game_id, defer_scratch=True):
            _set_download_progress(
                game_id,
                status="error",
                error="Virtualenv setup failed",
            )
            return

        version = metadata.get("version")
        _set_download_progress(
            game_id, progress=100, status="completed", error=None, version=version
        )
    except Exception as e:
        # Best-effort cleanup
        try:
            if download_path and os.path.isfile(download_path):
                os.remove(download_path)
        except Exception:
            pass

        _set_download_progress(
            game_id,
            status="error",
            error=str(e),
        )
    finally:
        with _DOWNLOAD_KEYS_LOCK:
            _DOWNLOAD_KEYS_IN_FLIGHT.discard((str(url), str(md5)))


def start_game_download_async(game_id):
    """
    Start an asynchronous game download identified by game_id.
    Used as the v2 behavior of the websocket download_app action.
    """
    if not game_id:
        return create_error_response(
            "download_app",
            ErrorCode.MISSING_PARAMETER,
            "Required information is missing",
            game_id=game_id,
        )

    if _is_game_download_active(game_id):
        return create_error_response(
            "download_app",
            ErrorCode.DOWNLOAD_ALREADY_IN_PROGRESS,
            "A download for this game is already in progress",
            game_id=game_id,
        )

    _DOWNLOAD_CANCEL_REQUESTED.discard(str(game_id))
    # Initialize / reset progress entry
    _set_download_progress(game_id, progress=0, status="pending", error=None)

    worker = threading.Thread(
        target=_download_game_worker,
        args=(game_id,),
        daemon=True,
    )
    worker.start()

    return {
        "action": "download_app",
        "game_id": game_id,
        "message": "Success",
    }


def start_game_download_async_with_url(game_id, url, md5):
    """
    Start an asynchronous game download using provided url and md5, tracking progress by game_id.
    """
    if not game_id:
        return create_error_response(
            "download_app",
            ErrorCode.MISSING_PARAMETER,
            "Required information is missing",
            game_id=game_id,
        )

    if not url or not md5:
        return create_error_response(
            "download_app",
            ErrorCode.MISSING_PARAMETER,
            "Required information is missing",
            game_id=game_id,
        )

    if _is_game_download_active(game_id):
        return create_error_response(
            "download_app",
            ErrorCode.DOWNLOAD_ALREADY_IN_PROGRESS,
            "A download for this game is already in progress",
            game_id=game_id,
        )

    key = (str(url or ""), str(md5 or ""))
    with _DOWNLOAD_KEYS_LOCK:
        if key in _DOWNLOAD_KEYS_IN_FLIGHT:
            return create_error_response(
                "download_app",
                ErrorCode.DOWNLOAD_ALREADY_IN_PROGRESS,
                "A download for this url and checksum is already in progress",
                game_id=game_id,
                url=url,
            )
        _DOWNLOAD_KEYS_IN_FLIGHT.add(key)

    _DOWNLOAD_CANCEL_REQUESTED.discard(str(game_id))
    # Initialize / reset progress entry
    _set_download_progress(game_id, progress=0, status="pending", error=None)

    worker = threading.Thread(
        target=_download_game_worker_with_url,
        args=(game_id, url, md5),
        daemon=True,
    )
    worker.start()

    return {
        "action": "download_app",
        "game_id": game_id,
        "message": "Success",
    }


def get_app_list():
    try:
        # List all directories in the apps directory
        apps_dir = _apps_path()

        app_list = []
        for name in os.listdir(apps_dir):
            app_path = os.path.join(apps_dir, name)
            if not os.path.isdir(app_path) or name.startswith("."):
                continue
            if not os.path.isfile(os.path.join(app_path, "main.py")):
                continue
            try:
                metadata = resolve_app_metadata(name)
                app_type = str(metadata.get("type") or "").strip()
                app_id = str(metadata.get("id") or "").strip()
                if app_type not in ("game", "widget") or not app_id:
                    continue
                manifest = {
                    "id": app_id,
                    "type": app_type,
                    "name": str(metadata.get("name") or app_id),
                    "version": str(metadata.get("version") or ""),
                    "preview": [],
                }
                app_list.append(
                    {
                        "name": name,
                        "conf": b64encode(
                            json.dumps(manifest).encode("utf-8")
                        ).decode("utf-8"),
                    }
                )
            except Exception:
                _log.debug("list_apps: skipping invalid app %s", name, exc_info=True)
        return {"action": "list_apps", "apps": app_list}
    except PermissionError:
        return handle_exception("list_apps", PermissionError(), "Failed to list apps")
    except Exception as e:
        return handle_exception("list_apps", e, "Failed to list apps")
