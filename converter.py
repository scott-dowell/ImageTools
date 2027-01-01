from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Callable, Dict, List

from PIL import Image, UnidentifiedImageError
try:
    from send2trash import send2trash as _send_to_trash
except ImportError:
    _send_to_trash = None

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tif", ".tiff"}
ProgressCallback = Callable[[int, int, str, Dict[str, Any] | None], str | None]


def _is_access_related_error(exc: Exception) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        error_number = int(getattr(exc, "errno", 0) or 0)
        windows_error_number = int(getattr(exc, "winerror", 0) or 0)
        return error_number in {13} or windows_error_number in {5, 32, 33}
    return False


def _is_corruption_error(exc: Exception) -> bool:
    if isinstance(exc, UnidentifiedImageError):
        return True
    if isinstance(exc, (OSError, ValueError)):
        message = str(exc).lower()
        return any(
            fragment in message
            for fragment in (
                "cannot identify image file",
                "broken data stream",
                "image file is truncated",
                "truncated",
                "corrupt",
            )
        )
    return False


def _recycle_file(path: Path) -> bool:
    if _send_to_trash is None:
        return False
    try:
        _send_to_trash(str(path))
        return True
    except OSError:
        return False


def _remove_source_file(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except (AttributeError, OSError):
        pass
    path.unlink(missing_ok=True)


def _normalize_folder_path(path: str | os.PathLike[str]) -> str:
    return str(Path(path)).replace("\\", "/")


def _is_convertible_image(path: Path) -> bool:
    return (
        path.is_file()
        and path.suffix.lower() in SUPPORTED_EXTENSIONS
        and not path.name.lower().startswith("converted")
    )


def discover_image_files(root: str | os.PathLike[str]) -> List[Path]:
    root_path = Path(root)
    if not root_path.exists():
        return []

    discovered: List[Path] = []
    for path in root_path.rglob("*"):
        if _is_convertible_image(path):
            discovered.append(path)

    return sorted(discovered)


def summarize_image_counts_by_folder(root: str | os.PathLike[str]) -> List[Dict[str, Any]]:
    root_path = Path(root)
    if not root_path.exists():
        return []

    folders: Dict[Path, int] = {}
    for path in root_path.rglob("*"):
        if _is_convertible_image(path):
            folders[path.parent] = folders.get(path.parent, 0) + 1

    summaries = [{"folder": str(folder), "count": count} for folder, count in sorted(folders.items(), key=lambda item: str(item[0]))]
    return summaries


def summarize_folder_status(root: str | os.PathLike[str]) -> List[Dict[str, Any]]:
    root_path = Path(root)
    summaries = summarize_image_counts_by_folder(root_path)
    folder_sizes: Dict[Path, int] = {}
    for path in root_path.rglob("*"):
        if _is_convertible_image(path):
            folder_sizes[path.parent] = folder_sizes.get(path.parent, 0) + path.stat().st_size

    return [{
        "folder": item["folder"],
        "count": item["count"],
        "status": "pending",
        "converted": 0,
        "skipped": 0,
        "saved_bytes": 0,
        "size_before_bytes": folder_sizes.get(Path(item["folder"]), 0),
        "size_after_bytes": 0,
        "savings_percent": 0,
        "progress": 0,
    } for item in summaries]


def build_folder_progress_summary(
    root: str | os.PathLike[str],
    processed_paths: List[Path] | None = None,
    completed_paths: List[Path] | None = None,
    conversion_results: List[Dict[str, Any]] | None = None,
    initial_folder_summaries: List[Dict[str, Any]] | None = None,
) -> List[Dict[str, Any]]:
    if conversion_results is None and processed_paths is not None and completed_paths is None and processed_paths and isinstance(processed_paths[0], dict):
        conversion_results = processed_paths
        processed_paths = []

    root_path = Path(root)
    summaries = [dict(item) for item in initial_folder_summaries] if initial_folder_summaries is not None else summarize_folder_status(root_path)
    folder_map = {item["folder"]: item for item in summaries}

    for item in summaries:
        item.setdefault("converted", 0)
        item.setdefault("skipped", 0)
        item.setdefault("saved_bytes", 0)
        item.setdefault("size_before_bytes", 0)
        item.setdefault("size_after_bytes", 0)
        item.setdefault("savings_percent", 0)
        item.setdefault("progress", 0)
        item.setdefault("size_before_bytes_for_percent", 0)

    if conversion_results:
        for result in conversion_results:
            source_path = Path(result.get("path", ""))
            if not source_path:
                continue
            folder = str(source_path.parent)
            item = folder_map.get(folder)
            if item is None:
                continue
            if result.get("status") == "converted":
                item["converted"] += 1
                if not item.get("size_before_bytes", 0):
                    item["size_before_bytes"] = int(result.get("size_before_bytes", 0) or 0)
                size_before_bytes = int(result.get("size_before_bytes", 0) or 0)
                item["size_before_bytes_for_percent"] = int(item.get("size_before_bytes_for_percent", 0) or 0) + size_before_bytes
                item["size_after_bytes"] += int(result.get("size_after_bytes", 0) or 0)
                item["saved_bytes"] += int(result.get("saved_bytes", 0) or 0)
            elif result.get("status") == "skipped" or str(result.get("status", "")).startswith("failed"):
                item["skipped"] += 1
            item["progress"] = int(round((item.get("converted", 0) + item.get("skipped", 0)) / item["count"] * 100)) if item["count"] else 100
            percent_baseline = item.get("size_before_bytes_for_percent", 0) or item.get("size_before_bytes", 0)
            if percent_baseline > 0:
                item["savings_percent"] = int(round((item.get("saved_bytes", 0) / max(percent_baseline, 1)) * 100)) if percent_baseline else 0
                item["savings_percent"] = max(0, min(100, item["savings_percent"]))
    else:
        for source_path in completed_paths or []:
            folder = str(source_path.parent)
            item = folder_map.get(folder)
            if item is None:
                continue
            output_path = source_path.parent / "Converted.webp" / f"{source_path.stem}.webp"
            if output_path.exists():
                item["converted"] += 1
                output_size = output_path.stat().st_size
                item["size_after_bytes"] += output_size
                item["saved_bytes"] += max(source_path.stat().st_size - output_size, 0)
            else:
                item["converted"] += 1
            item["progress"] = int(round((item.get("converted", 0) + item.get("skipped", 0)) / item["count"] * 100)) if item["count"] else 100
            percent_baseline = item.get("size_before_bytes_for_percent", 0) or item.get("size_before_bytes", 0)
            if percent_baseline > 0:
                item["savings_percent"] = int(round((item.get("saved_bytes", 0) / max(percent_baseline, 1)) * 100)) if percent_baseline else 0
                item["savings_percent"] = max(0, min(100, item["savings_percent"]))

    return list(folder_map.values())


def update_folder_statuses(statuses: List[Dict[str, Any]], folder: str, status: str) -> List[Dict[str, Any]]:
    normalized_folder = _normalize_folder_path(folder)
    updated = [dict(item) for item in statuses]
    for item in updated:
        if _normalize_folder_path(item.get("folder", "")) == normalized_folder:
            item["status"] = status
            break
    return updated


def cleanup_legacy_converted_folders(root: str | os.PathLike[str]) -> Dict[str, int]:
    root_path = Path(root)
    moved = 0
    removed_folders = 0
    skipped = 0

    if not root_path.exists():
        return {"moved": 0, "removed_folders": 0, "skipped": 0}

    for converted_dir in sorted(root_path.rglob("Converted.webp"), key=lambda value: str(value)):
        if not converted_dir.is_dir():
            continue
        parent_dir = converted_dir.parent
        for child in sorted(converted_dir.iterdir(), key=lambda value: value.name.lower()):
            if not child.is_file():
                continue
            target_path = parent_dir / child.name
            if target_path.exists() and target_path != child:
                skipped += 1
                continue
            child.replace(target_path)
            moved += 1
        try:
            converted_dir.rmdir()
        except OSError:
            pass
        removed_folders += 1

    return {"moved": moved, "removed_folders": removed_folders, "skipped": skipped}


def convert_tree(
    root: str | os.PathLike[str],
    quality: int = 85,
    on_progress: ProgressCallback | None = None,
) -> Dict[str, Any]:
    root_path = Path(root)
    discovered_files = discover_image_files(root_path)
    initial_folder_summaries = summarize_folder_status(root_path)
    results: Dict[str, Any] = {
        "root": str(root_path),
        "converted_count": 0,
        "skipped_count": 0,
        "recycled_count": 0,
        "processed_count": 0,
        "files": [],
    }
    processed_paths: List[Path] = []
    completed_paths: List[Path] = []
    conversion_results: List[Dict[str, Any]] = []

    for index, source_path in enumerate(discovered_files, start=1):
        if on_progress is not None:
            sig = None
            try:
                sig = on_progress(index - 1, len(discovered_files), str(source_path), None)
            except TypeError:
                sig = on_progress(index - 1, len(discovered_files), str(source_path))
            if sig == "stop":
                break

        output_path = source_path.with_suffix(".webp")

        try:
            with Image.open(source_path) as img:
                img.load()
                if img.mode in {"RGBA", "LA", "P"}:
                    img = img.convert("RGBA")
                else:
                    img = img.convert("RGB")
                img.save(output_path, "WEBP", quality=quality)
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            results["skipped_count"] += 1
            status = "failed"
            if _is_access_related_error(exc):
                status = "failed_permission"
            elif _is_corruption_error(exc):
                if _recycle_file(source_path):
                    results["recycled_count"] += 1
                    status = "failed_recycled"
                else:
                    status = "failed_corrupt"

            error_message = str(exc)
            file_result = {"path": str(source_path), "status": status}
            progress_result = {"path": str(source_path), "status": status}
            if error_message:
                file_result["error"] = error_message
                progress_result["error"] = error_message

            results["files"].append(file_result)
            conversion_results.append(progress_result)
        else:
            size_before_bytes = source_path.stat().st_size
            try:
                _remove_source_file(source_path)
            except (PermissionError, OSError) as exc:
                results["skipped_count"] += 1
                status = "failed_permission" if _is_access_related_error(exc) else "failed"
                file_result = {"path": str(source_path), "status": status}
                progress_result = {"path": str(source_path), "status": status}
                error_message = str(exc)
                if error_message:
                    file_result["error"] = error_message
                    progress_result["error"] = error_message
                results["files"].append(file_result)
                conversion_results.append(progress_result)
                try:
                    output_path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                output_size = output_path.stat().st_size
                saved_bytes = max(size_before_bytes - output_size, 0)
                results["converted_count"] += 1
                results["files"].append({
                    "path": str(source_path),
                    "status": "converted",
                    "output": str(output_path),
                    "size_before_bytes": size_before_bytes,
                    "size_after_bytes": output_size,
                    "saved_bytes": saved_bytes,
                })
                conversion_results.append({
                    "path": str(source_path),
                    "status": "converted",
                    "size_before_bytes": size_before_bytes,
                    "size_after_bytes": output_size,
                    "saved_bytes": saved_bytes,
                })

        processed_paths.append(source_path)
        completed_paths.append(source_path)

        if on_progress is not None:
            sig = None
            try:
                sig = on_progress(index, len(discovered_files), str(source_path), conversion_results[-1])
            except TypeError:
                sig = on_progress(index, len(discovered_files), str(source_path))
            
            if sig == "stop":
                break

    results["processed_count"] = len(processed_paths)
    results["folder_progress"] = build_folder_progress_summary(
        root_path,
        processed_paths,
        completed_paths,
        conversion_results=conversion_results,
        initial_folder_summaries=initial_folder_summaries,
    )
    return results
