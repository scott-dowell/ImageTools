from datetime import datetime
import os
import stat
from pathlib import Path

from PIL import Image

import app as app_module
import converter as converter_module
from app import APP_VERSION, _update_folder_statuses_for_progress, select_folder_path, write_uploaded_folder
from converter import (
    build_folder_progress_summary,
    cleanup_legacy_converted_folders,
    convert_tree,
    discover_image_files,
    summarize_folder_status,
    summarize_image_counts_by_folder,
    update_folder_statuses,
    _remove_source_file,
)


def test_select_folder_path_uses_the_provided_chooser() -> None:
    selected_path = select_folder_path(lambda: "C:/images")

    assert selected_path == "C:/images"


def test_write_uploaded_folder_preserves_relative_paths(tmp_path: Path) -> None:
    class FakeUpload:
        def __init__(self, filename: str, payload: bytes) -> None:
            self.filename = filename
            self._payload = payload

        def save(self, destination: Path) -> None:
            destination.write_bytes(self._payload)

    destination_root = tmp_path / "uploaded"
    written_root = write_uploaded_folder(
        [FakeUpload("nested/one.jpg", b"img"), FakeUpload("README.txt", b"read")],
        destination_root,
        "photos",
    )

    assert written_root == destination_root / "photos"
    assert (written_root / "nested" / "one.jpg").exists()
    assert (written_root / "README.txt").exists()


def test_remove_source_file_clears_readonly_attribute(tmp_path: Path) -> None:
    source = tmp_path / "readonly.jpg"
    source.write_bytes(b"image")
    os.chmod(source, stat.S_IREAD)

    _remove_source_file(source)

    assert not source.exists()


def test_api_preview_lists_convertible_images_in_folder(tmp_path: Path) -> None:
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (16, 16)).save(folder / "one.jpg")
    (folder / "notes.txt").write_text("not an image")

    client = app_module.app.test_client()
    response = client.get("/api/preview", query_string={"folder": str(folder), "root": str(tmp_path)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["count"] == 1
    assert payload["images"][0]["name"] == "one.jpg"


def test_api_preview_rejects_folder_outside_root(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-preview"
    outside.mkdir(exist_ok=True)

    client = app_module.app.test_client()
    response = client.get("/api/preview", query_string={"folder": str(outside), "root": str(tmp_path)})

    assert response.status_code == 403


def test_browse_folder_skips_children_that_raise_permission_error(monkeypatch: object, tmp_path: Path) -> None:
    root = tmp_path / "root"
    blocked_dir = root / "blocked"
    safe_dir = root / "safe"
    blocked_dir.mkdir(parents=True)
    safe_dir.mkdir()

    real_iterdir = Path.iterdir

    def fake_iterdir(self: Path):
        if self == root:
            return iter([blocked_dir, safe_dir])
        if self == blocked_dir:
            raise PermissionError("denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)

    client = app_module.app.test_client()
    response = client.get("/api/browse", query_string={"path": str(root)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["path"].replace("\\", "/") == str(root).replace("\\", "/")
    assert "safe" in [item["name"] for item in payload["dirs"]]


def test_browse_folder_avoids_expensive_nested_child_scans(monkeypatch: object, tmp_path: Path) -> None:
    root = tmp_path / "root"
    child = root / "child"
    child.mkdir(parents=True)
    (child / "deep").mkdir()

    real_scandir = __import__("os").scandir

    def fake_scandir(path: str):
        if path == str(child):
            raise AssertionError("browse_folder should not inspect nested child folders just to decide has_children")
        return real_scandir(path)

    monkeypatch.setattr(__import__("os"), "scandir", fake_scandir)

    client = app_module.app.test_client()
    response = client.get("/api/browse", query_string={"path": str(root)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["path"].replace("\\", "/") == str(root).replace("\\", "/")
    assert any(item["name"] == "child" for item in payload["dirs"])


def test_discover_and_convert_images(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()

    image_path = source_dir / "sample.png"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(image_path)

    discovered = discover_image_files(source_dir)
    assert len(discovered) == 1

    result = convert_tree(source_dir)

    assert result["converted_count"] == 1
    output_path = source_dir / "sample.webp"
    assert output_path.exists()
    assert output_path.stat().st_size > 0
    assert not image_path.exists()


def test_convert_tree_reports_progress(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()

    for name, color in (("one.png", (255, 0, 0)), ("two.jpg", (0, 255, 0))):
        image_path = source_dir / name
        Image.new("RGB", (64, 64), color=color).save(image_path)

    events = []

    def on_progress(processed: int, total: int, current_path: str) -> None:
        events.append((processed, total, current_path))

    result = convert_tree(source_dir, on_progress=on_progress)

    assert result["converted_count"] == 2
    assert len(events) >= 4  # Start/Finish for each of 2 files
    assert events[0][0] == 0  # Starting first file
    assert events[-1][0] == 2  # Finished second file


def test_convert_tree_can_be_interrupted(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()

    for i in range(5):
        Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_dir / f"img_{i}.png")

    events = []

    def on_progress(processed: int, total: int, current_path: str, result: dict) -> str:
        events.append(processed)
        if processed == 2:
            return "stop"
        return None

    result = convert_tree(source_dir, on_progress=on_progress)

    # Should have stopped after 2
    assert result["converted_count"] == 2
    assert len(events) == 4  # (0, 1, 1, 2)
    assert len(discover_image_files(source_dir)) == 3  # 5 total - 2 converted


def test_api_pause_and_stop_routes() -> None:
    client = app_module.app.test_client()

    with app_module._run_lock:
        app_module._run_state["paused"] = False
        app_module._run_state["stop_requested"] = False

    # Test pause toggle
    resp = client.post("/api/pause")
    assert resp.status_code == 200
    assert resp.get_json()["paused"] is True
    assert app_module._run_state["paused"] is True

    resp = client.post("/api/pause")
    assert resp.get_json()["paused"] is False
    assert app_module._run_state["paused"] is False

    # Test stop
    resp = client.post("/api/stop")
    assert resp.status_code == 200
    assert resp.get_json()["stop_requested"] is True
    assert app_module._run_state["stop_requested"] is True


def test_cleanup_legacy_converted_folders_moves_files_and_removes_folder(tmp_path: Path) -> None:
    source_dir = tmp_path / "images" / "set-a"
    legacy_dir = source_dir / "Converted.webp"
    source_dir.mkdir(parents=True)
    legacy_dir.mkdir()

    legacy_file = legacy_dir / "sample.webp"
    legacy_file.write_bytes(b"webp")

    result = cleanup_legacy_converted_folders(tmp_path / "images")

    assert result == {"moved": 1, "removed_folders": 1, "skipped": 0}
    assert (source_dir / "sample.webp").exists()
    assert not legacy_dir.exists()


def test_index_page_includes_current_app_version() -> None:
    client = app_module.app.test_client()

    response = client.get("/")

    assert response.status_code == 200
    assert APP_VERSION == "1.0.16"
    assert f"v{app_module.APP_VERSION}" in response.get_data(as_text=True)


def test_index_page_includes_thumbnail_lightbox() -> None:
    client = app_module.app.test_client()

    response = client.get("/")
    html = response.get_data(as_text=True)

    assert 'id="previewLightbox"' in html
    assert "openPreviewLightbox" in html
    assert "closePreviewLightbox" in html
    assert 'id="previewLightboxPrevious"' in html
    assert 'id="previewLightboxNext"' in html
    assert "ArrowLeft" in html
    assert "ArrowRight" in html


def test_index_page_uses_scrollable_preview_minimum_height() -> None:
    client = app_module.app.test_client()

    response = client.get("/")
    html = response.get_data(as_text=True)

    assert "min-height: 256px;" in html
    assert "overflow-y: auto;" in html
    assert "height: 128px;" in html
    assert "min-height: 256px;" in html


def test_api_cleanup_route_reports_results(tmp_path: Path) -> None:
    source_dir = tmp_path / "images" / "set-b"
    legacy_dir = source_dir / "Converted.webp"
    source_dir.mkdir(parents=True)
    legacy_dir.mkdir()
    (legacy_dir / "photo.webp").write_bytes(b"webp")

    client = app_module.app.test_client()
    response = client.post("/api/cleanup", json={"root": str(tmp_path / "images")})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "completed"
    assert payload["moved"] == 1
    assert payload["removed_folders"] == 1
    assert payload["skipped"] == 0


def test_api_cleanup_route_uses_last_run_root_when_root_is_missing(tmp_path: Path) -> None:
    source_dir = tmp_path / "images" / "set-c"
    legacy_dir = source_dir / "Converted.webp"
    source_dir.mkdir(parents=True)
    legacy_dir.mkdir()
    (legacy_dir / "photo.webp").write_bytes(b"webp")
    app_module._run_state["root"] = str(tmp_path / "images")

    client = app_module.app.test_client()
    response = client.post("/api/cleanup", json={})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "completed"
    assert payload["moved"] == 1


def test_api_scan_refreshes_shared_run_state(tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    (first_root / "old-folder").mkdir(parents=True)
    (second_root / "new-folder").mkdir(parents=True)
    Image.new("RGB", (32, 32), color=(255, 0, 0)).save(first_root / "old-folder" / "old.jpg")
    Image.new("RGB", (32, 32), color=(0, 255, 0)).save(second_root / "new-folder" / "new.jpg")

    app_module._run_state.update({
        "state": "done",
        "root": str(first_root),
        "total": 99,
        "converted_count": 99,
        "skipped_count": 11,
        "recycled_count": 2,
        "folders": [{"folder": str(first_root / "old-folder"), "count": 99, "status": "done"}],
    })

    client = app_module.app.test_client()
    response = client.post("/api/scan", json={"root": str(second_root)})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["root"] == str(second_root)
    assert payload["count"] == 1
    assert payload["folders"] == summarize_folder_status(second_root)

    state = app_module._run_state_for_json()
    assert state["state"] == "idle"
    assert state["root"] == str(second_root)
    assert state["total"] == 1
    assert state["converted_count"] == 0
    assert state["skipped_count"] == 0
    assert state["recycled_count"] == 0
    assert state["folders"] == summarize_folder_status(second_root)


def test_summarize_image_counts_by_folder(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    (source_dir / "first").mkdir(parents=True)
    (source_dir / "second").mkdir(parents=True)

    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_dir / "first" / "one.jpg")
    Image.new("RGB", (64, 64), color=(0, 255, 0)).save(source_dir / "first" / "two.png")
    Image.new("RGB", (64, 64), color=(0, 0, 255)).save(source_dir / "second" / "three.jpeg")

    summary = summarize_image_counts_by_folder(source_dir)

    assert summary == [
        {"folder": str(source_dir / "first"), "count": 2},
        {"folder": str(source_dir / "second"), "count": 1},
    ]


def test_summarize_image_counts_by_folder_returns_folder_rows_for_table(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    (source_dir / "nested").mkdir(parents=True)
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_dir / "nested" / "one.jpg")

    summary = summarize_image_counts_by_folder(source_dir)

    assert summary[0]["folder"] == str(source_dir / "nested")
    assert summary[0]["count"] == 1


def test_summarize_image_counts_by_folder_excludes_non_convertible_files(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    only_converted_dir = source_dir / "only-converted"
    convertible_dir = source_dir / "convertible"
    only_converted_dir.mkdir(parents=True)
    convertible_dir.mkdir(parents=True)

    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(only_converted_dir / "converted-one.jpg")
    Image.new("RGB", (64, 64), color=(0, 255, 0)).save(only_converted_dir / "converted-two.png")
    Image.new("RGB", (64, 64), color=(0, 0, 255)).save(convertible_dir / "photo.jpg")

    summary = summarize_image_counts_by_folder(source_dir)

    assert summary == [{"folder": str(convertible_dir), "count": 1}]


def test_summarize_folder_status_defaults_to_pending(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    (source_dir / "nested").mkdir(parents=True)
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_dir / "nested" / "one.jpg")

    summary = summarize_folder_status(source_dir)

    assert summary[0]["folder"] == str(source_dir / "nested")
    assert summary[0]["status"] == "pending"


def test_summarize_folder_status_tracks_size_before_bytes(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    folder_dir = source_dir / "folder"
    folder_dir.mkdir(parents=True)

    source_path = folder_dir / "one.jpg"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_path)

    summary = summarize_folder_status(source_dir)

    assert summary[0]["folder"] == str(folder_dir)
    assert summary[0]["size_before_bytes"] == source_path.stat().st_size
    assert summary[0]["size_after_bytes"] == 0
    assert summary[0]["savings_percent"] == 0


def test_webp_files_are_skipped(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()

    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_dir / "sample.jpg")
    Image.new("RGB", (64, 64), color=(0, 255, 0)).save(source_dir / "existing.webp")

    discovered = discover_image_files(source_dir)
    assert [path.name for path in discovered] == ["sample.jpg"]

    result = convert_tree(source_dir)
    assert result["converted_count"] == 1
    assert (source_dir / "existing.webp").exists()
    assert (source_dir / "sample.webp").exists()


def test_convert_tree_recycles_corrupt_files(tmp_path: Path, monkeypatch: object) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()
    corrupt_path = source_dir / "broken.jpg"
    corrupt_path.write_bytes(b"not-a-real-image")
    recycled_paths = []

    def fake_recycle(path: str) -> None:
        recycled_paths.append(path)
        Path(path).unlink(missing_ok=True)

    monkeypatch.setattr(converter_module, "_send_to_trash", fake_recycle)

    result = convert_tree(source_dir)

    assert result["converted_count"] == 0
    assert result["skipped_count"] == 1
    assert result["recycled_count"] == 1
    assert result["files"][0]["status"] == "failed_recycled"
    assert recycled_paths == [str(corrupt_path)]
    assert not corrupt_path.exists()


def test_convert_tree_keeps_permission_failures(tmp_path: Path, monkeypatch: object) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()
    source_path = source_dir / "sample.jpg"
    Image.new("RGB", (32, 32), color=(255, 0, 0)).save(source_path)

    def fake_open(path: Path):
        raise PermissionError("access denied")

    monkeypatch.setattr(converter_module.Image, "open", fake_open)

    result = convert_tree(source_dir)

    assert result["converted_count"] == 0
    assert result["skipped_count"] == 1
    assert result["recycled_count"] == 0
    assert result["files"][0]["status"] == "failed_permission"
    assert source_path.exists()


def test_update_run_state_clears_progress_when_done() -> None:
    app_module._run_state.update({
        "state": "running",
        "phase": "converting",
        "current_file": "C:/tmp/example.jpg",
        "progress_percent": 100.0,
    })

    app_module._update_run_state(
        state="done",
        phase="complete",
        converted_count=1,
        skipped_count=0,
        completed_at=datetime.utcnow(),
        result={},
    )

    assert app_module._run_state["state"] == "done"
    assert app_module._run_state["current_file"] == ""
    assert app_module._run_state["progress_percent"] == 0.0


def test_run_conversion_leaves_completed_folders_in_done_state(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    folder_dir = source_dir / "folder"
    folder_dir.mkdir(parents=True)

    image_path = folder_dir / "one.jpg"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(image_path)

    thread = app_module.threading.Thread(target=app_module._run_conversion, args=(str(source_dir), 85))
    thread.start()
    thread.join(timeout=5)

    assert app_module._run_state["state"] == "done"
    completed_folder = next(item for item in app_module._run_state["folders"] if item["folder"] == str(folder_dir))
    assert completed_folder["status"] == "done"


def test_run_conversion_marks_partial_run_when_not_all_files_processed(tmp_path: Path, monkeypatch: object) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()
    for name in ("one.jpg", "two.jpg"):
        Image.new("RGB", (16, 16)).save(source_dir / name)

    monkeypatch.setattr(app_module, "convert_tree", lambda *args, **kwargs: {
        "root": str(source_dir),
        "converted_count": 1,
        "skipped_count": 0,
        "recycled_count": 0,
        "processed_count": 1,
        "folder_progress": app_module.summarize_folder_status(source_dir),
        "files": [],
    })

    app_module._run_conversion(str(source_dir), 85)

    assert app_module._run_state["completion_status"] == "partial"
    assert app_module._run_state["processed"] == 1
    assert app_module._run_state["total"] == 2
    assert app_module._run_state["progress_percent"] == 50.0


def test_update_folder_statuses_transitions_folder_states() -> None:
    statuses = [
        {"folder": "C:/one", "status": "pending"},
        {"folder": "C:/two", "status": "pending"},
    ]

    updated = update_folder_statuses(statuses, "C:/one", "converting")
    updated = update_folder_statuses(updated, "C:/one", "done")

    assert updated[0]["status"] == "done"
    assert updated[1]["status"] == "pending"


def test_update_folder_statuses_for_progress_marks_previous_folder_done() -> None:
    statuses = [
        {"folder": "/tmp/one", "count": 1, "status": "converting"},
        {"folder": "/tmp/two", "count": 1, "status": "pending"},
    ]

    updated, current_folder = _update_folder_statuses_for_progress(statuses, "/tmp/two/image.jpg", "/tmp/one")

    assert current_folder == app_module._normalize_folder_path("/tmp/two")
    assert updated[0]["status"] == "done"
    assert updated[1]["status"] == "converting"


def test_update_folder_statuses_for_progress_normalizes_dot_segments(tmp_path: Path) -> None:
    folder_dir = tmp_path / "images" / "folder"
    folder_dir.mkdir(parents=True)

    statuses = [{"folder": str(folder_dir), "status": "pending"}]
    current_path = folder_dir / "." / "image.jpg"

    updated, current_folder = _update_folder_statuses_for_progress(statuses, str(current_path), None)

    assert current_folder == app_module._normalize_folder_path(str(folder_dir))
    assert updated[0]["status"] == "converting"


def test_on_progress_does_not_accumulate_path_history() -> None:
    app_module._run_state.update({
        "processed_paths": [Path("old.jpg")],
        "completed_paths": [Path("old.jpg")],
    })

    app_module._on_progress(1, 3, "C:/tmp/example.jpg", {"status": "converted"})

    assert app_module._run_state["processed_paths"] == []
    assert app_module._run_state["completed_paths"] == []


def test_on_progress_accumulates_folder_totals_across_files(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    folder_dir = source_dir / "folder"
    folder_dir.mkdir(parents=True)

    first_path = folder_dir / "one.jpg"
    second_path = folder_dir / "two.jpg"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(first_path)
    Image.new("RGB", (64, 64), color=(0, 255, 0)).save(second_path)

    output_dir = folder_dir / "Converted.webp"
    output_dir.mkdir(exist_ok=True)
    (output_dir / "one.webp").write_bytes(b"1234567890")
    (output_dir / "two.webp").write_bytes(b"12345678901234567890")

    app_module._run_state.update({
        "root": str(source_dir),
        "folders": [{"folder": str(folder_dir), "count": 2, "status": "pending", "converted": 0, "skipped": 0, "saved_bytes": 0, "size_before_bytes": 200, "size_after_bytes": 0, "savings_percent": 0, "progress": 0}],
        "processed_paths": [],
        "completed_paths": [],
        "current_file": "",
    })

    app_module._on_progress(1, 2, str(first_path), {"status": "converted", "size_before_bytes": 100, "size_after_bytes": 50, "saved_bytes": 50})
    app_module._on_progress(2, 2, str(second_path), {"status": "converted", "size_before_bytes": 100, "size_after_bytes": 50, "saved_bytes": 50})

    folder_state = next(item for item in app_module._run_state["folders"] if item["folder"] == str(folder_dir))
    assert folder_state["converted"] == 2


def test_api_pause_toggles_state() -> None:
    client = app_module.app.test_client()

    with app_module._run_lock:
        app_module._run_state["paused"] = False

    response = client.post("/api/pause")
    assert response.status_code == 200
    assert response.get_json()["paused"] is True
    with app_module._run_lock:
        assert app_module._run_state["paused"] is True

    response = client.post("/api/pause")
    assert response.status_code == 200
    assert response.get_json()["paused"] is False
    with app_module._run_lock:
        assert app_module._run_state["paused"] is False


def test_api_stop_sets_state() -> None:
    client = app_module.app.test_client()

    with app_module._run_lock:
        app_module._run_state["stop_requested"] = False

    response = client.post("/api/stop")
    assert response.status_code == 200
    assert response.get_json()["stop_requested"] is True
    with app_module._run_lock:
        assert app_module._run_state["stop_requested"] is True


def test_on_progress_returns_stop_when_requested() -> None:
    with app_module._run_lock:
        app_module._run_state["stop_requested"] = True
        app_module._run_state["paused"] = False

    result = app_module._on_progress(1, 10, "test.jpg")
    assert result == "stop"


def test_on_progress_waits_when_paused() -> None:
    import time
    import threading

    with app_module._run_lock:
        app_module._run_state["paused"] = True
        app_module._run_state["stop_requested"] = False
        app_module._run_state["processed"] = 0

    def unpause_later():
        time.sleep(0.5)
        with app_module._run_lock:
            app_module._run_state["paused"] = False

    threading.Thread(target=unpause_later).start()

    start_time = time.time()
    app_module._on_progress(1, 10, "test.jpg")
    end_time = time.time()

    assert end_time - start_time >= 0.5
    with app_module._run_lock:
        assert app_module._run_state["processed"] == 1


def test_convert_tree_stops_midway(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    source_dir.mkdir()
    for i in range(5):
        Image.new("RGB", (10, 10)).save(source_dir / f"img{i}.jpg")

    processed_files = []
    def stop_callback(processed, total, path, result=None):
        processed_files.append(path)
        if processed == 2:
            return "stop"
        return None

    result = convert_tree(source_dir, on_progress=stop_callback)

    assert len(processed_files) == 4
    assert result["converted_count"] == 2
    second_file_path = Path(processed_files[3])
    assert not second_file_path.exists()
    assert second_file_path.with_suffix(".webp").exists()


def test_build_folder_progress_summary_tracks_counts_and_saved_size(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    folder_dir = source_dir / "folder"
    folder_dir.mkdir(parents=True)

    source_path = folder_dir / "one.jpg"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_path)

    summary = build_folder_progress_summary(source_dir, [{"path": str(source_path), "status": "converted", "output": str(source_path.with_suffix(".webp")), "size_before_bytes": 100, "size_after_bytes": 100, "saved_bytes": 50}])

    assert summary[0]["folder"] == str(folder_dir)
    assert summary[0]["count"] == 1
    assert summary[0]["status"] == "pending"
    assert summary[0]["converted"] == 1
    assert summary[0]["skipped"] == 0
    assert summary[0]["saved_bytes"] == 50
    assert summary[0]["size_before_bytes"] == source_path.stat().st_size
    assert summary[0]["size_after_bytes"] == 100
    assert summary[0]["savings_percent"] == 50
    assert summary[0]["progress"] == 100


def test_on_progress_updates_folder_metrics_from_conversion_result(tmp_path: Path) -> None:
    source_dir = tmp_path / "images"
    folder_dir = source_dir / "folder"
    folder_dir.mkdir(parents=True)

    source_path = folder_dir / "one.jpg"
    Image.new("RGB", (64, 64), color=(255, 0, 0)).save(source_path)

    app_module._run_state.update({
        "root": str(source_dir),
        "folders": [{"folder": str(folder_dir), "count": 1, "status": "pending", "converted": 0, "skipped": 0, "saved_bytes": 0, "size_before_bytes": source_path.stat().st_size, "size_after_bytes": 0, "savings_percent": 0, "progress": 0}],
        "processed_paths": [],
        "completed_paths": [],
        "current_file": "",
    })

    app_module._on_progress(
        1,
        1,
        str(source_path),
        {
            "status": "converted",
            "size_before_bytes": 100,
            "size_after_bytes": 100,
            "saved_bytes": 50,
        },
    )

    folder_state = next(item for item in app_module._run_state["folders"] if item["folder"] == str(folder_dir))
    assert folder_state["converted"] == 1
    assert folder_state["size_after_bytes"] == 100
    assert folder_state["saved_bytes"] == 50
    assert folder_state["savings_percent"] == 50
    assert folder_state["progress"] == 100


def test_run_state_exposes_session_summary_fields() -> None:
    app_module._run_state.update({
        "state": "running",
        "phase": "converting",
        "total": 3,
        "processed": 2,
        "converted_count": 1,
        "skipped_count": 1,
        "recycled_count": 1,
        "current_file": "C:/tmp/example.jpg",
        "progress_percent": 66.7,
        "saved_bytes": 0,
    })

    session_state = app_module._run_state_for_json()

    assert session_state["total"] == 3
    assert session_state["processed"] == 2
    assert session_state["converted_count"] == 1
    assert session_state["skipped_count"] == 1
    assert session_state["recycled_count"] == 1
    assert session_state["progress_percent"] == 66.7
    assert session_state["current_file"] == "C:/tmp/example.jpg"
    assert session_state["saved_bytes"] == 0


def test_run_state_includes_eta_seconds_for_running_jobs() -> None:
    app_module._run_state.update({
        "state": "running",
        "total": 10,
        "processed": 2,
        "started_at": datetime.utcnow(),
    })

    session_state = app_module._run_state_for_json()

    assert isinstance(session_state["eta_seconds"], int)
    assert session_state["eta_seconds"] >= 0
