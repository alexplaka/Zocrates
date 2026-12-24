"""Unit tests for note item-pane status parity and direct note refresh."""

import logging
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from zocrates.config import get_auth_token
from zocrates.fast_api_app import app
from zocrates.rag.document_processor import (
    DocumentProcessor,
    materialize_note_bundle,
)
from zocrates.rag.library_syncer import LibrarySyncer
from zocrates.rag.zotero_db import ZoteroDB
from tests.unit.test_note_bundle_startup_sweep import (
    _FakeNoteStore,
    _add_zotero_note,
    _init_mock_zotero_db,
    _mark_deleted,
)


class _NoteStore(_FakeNoteStore):
    """Fake note store adding the presence-only ``is_ingested`` compatibility read."""

    def is_ingested(self, item_key: str) -> bool:
        with self.lock:
            return bool(self.rows.get(item_key))


def _add_parent(sqlite_path: Path, item_id: int, key: str, title: str) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 1, ?)",
            (item_id, key),
        )
        conn.execute("INSERT OR IGNORE INTO fields (fieldID, fieldName) VALUES (1, 'title')")
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)",
            (item_id, title),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 1, ?)",
            (item_id, item_id),
        )
        conn.commit()


def _update_note(sqlite_path: Path, item_id: int, column: str, value) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(f"UPDATE itemNotes SET {column} = ? WHERE itemID = ?", (value, item_id))
        conn.commit()


def _add_attachment(
    sqlite_path: Path,
    item_id: int,
    key: str,
    parent_item_id: int,
    content_type: str = "application/pdf",
    path: str = "storage:paper.pdf",
) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 2, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemAttachments (itemID, parentItemID, contentType, path) "
            "VALUES (?, ?, ?, ?)",
            (item_id, parent_item_id, content_type, path),
        )
        conn.commit()


def _add_annotation_item(sqlite_path: Path, item_id: int, key: str) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT OR IGNORE INTO itemTypes (itemTypeID, typeName) VALUES (4, 'annotation')")
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 4, ?)",
            (item_id, key),
        )
        conn.commit()


@pytest.fixture(autouse=True)
def reset_sse_app_status():
    import sse_starlette.sse

    sse_starlette.sse.AppStatus.should_exit_event = None
    yield
    sse_starlette.sse.AppStatus.should_exit_event = None


@pytest.fixture
def client():
    return TestClient(app, headers={"Authorization": f"Bearer {get_auth_token()}"})


@pytest.fixture
def note_env(tmp_path: Path):
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir()
    sqlite_path = zotero_dir / "zotero.sqlite"
    storage_dir = zotero_dir / "storage"
    storage_dir.mkdir()
    _init_mock_zotero_db(sqlite_path)

    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    cache_dir.mkdir(parents=True)

    syncer = LibrarySyncer.__new__(LibrarySyncer)
    syncer._zotero_data_dir = zotero_dir
    syncer.db = ZoteroDB(sqlite_path, storage_dir)
    syncer.processor = DocumentProcessor(cache_dir)
    store = _NoteStore()
    syncer.store = store
    return syncer, cache_dir, sqlite_path, store


def _get_status(client: TestClient, syncer: LibrarySyncer, item_key: str) -> dict:
    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer):
        res = client.get(f"/items/{item_key}/status")
    assert res.status_code == 200
    return res.json()


def _post_ingest(client: TestClient, syncer: LibrarySyncer, item_keys: list[str]) -> dict:
    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer):
        res = client.post("/items/ingest", json={"item_keys": item_keys})
    assert res.status_code == 200
    return res.json()


def _index_note(syncer: LibrarySyncer, note_key: str) -> str:
    note = syncer.db.get_note_by_key(note_key)
    assert note is not None
    return syncer._sync_note_index(note)


def test_status_active_note_indexed_payload(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_INDEXED", "Indexed Note", "<p>Stable body.</p>")
    assert _index_note(syncer, "NOTE_INDEXED") == "processed"

    data = _get_status(client, syncer, "NOTE_INDEXED")

    assert data["item_kind"] == "note"
    assert data["note_state"] == "indexed"
    assert data["is_trashed"] is False
    assert data["item_key"] == "NOTE_INDEXED"
    assert data["title"] == "Indexed Note"
    assert data["parent_title"] == ""
    assert data["parent_item_key"] == ""
    assert data["is_cached"] is True
    assert data["is_indexed"] is True
    assert data["markdown_path"] == str(cache_dir / "NOTE_INDEXED" / "document.md")
    assert data["metadata"]["converter_id"] == "zotero_note_converter"
    assert data["metadata"]["content_type"] == "text/note"
    assert data["metadata"]["markdown_path"] == data["markdown_path"]
    assert data["failed_converters"] == {}
    assert data["attachments"] == []


def test_status_active_note_pending_index(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_PENDING", "Pending Note", "<p>Body.</p>")
    note = syncer.db.get_note_by_key("NOTE_PENDING")
    materialize_note_bundle(note, syncer, cache_dir)

    data = _get_status(client, syncer, "NOTE_PENDING")

    assert data["item_kind"] == "note"
    assert data["note_state"] == "pending_index"
    assert data["is_cached"] is True
    assert data["is_indexed"] is False


def test_status_active_note_not_materialized(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_FRESH", "Fresh Note", "<p>Body.</p>")

    data = _get_status(client, syncer, "NOTE_FRESH")

    assert data["item_kind"] == "note"
    assert data["note_state"] == "not_materialized"
    assert data["is_cached"] is False
    assert data["is_indexed"] is False
    assert data["markdown_path"] is None


def test_status_active_note_stale_on_html_title_parent_and_bundle_drift(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_DRIFT", "Drift Note", "<p>Original body.</p>")
    _index_note(syncer, "NOTE_DRIFT")
    assert _get_status(client, syncer, "NOTE_DRIFT")["note_state"] == "indexed"

    _update_note(sqlite_path, 10, "note", "<p>Edited body.</p>")
    assert _get_status(client, syncer, "NOTE_DRIFT")["note_state"] == "stale"

    assert _index_note(syncer, "NOTE_DRIFT") == "processed"
    _update_note(sqlite_path, 10, "title", "Renamed Note")
    assert _get_status(client, syncer, "NOTE_DRIFT")["note_state"] == "stale"

    assert _index_note(syncer, "NOTE_DRIFT") == "processed"
    _add_parent(sqlite_path, 1, "PARENT_ONE", "Parent Paper")
    _update_note(sqlite_path, 10, "parentItemID", 1)
    assert _get_status(client, syncer, "NOTE_DRIFT")["note_state"] == "stale"

    assert _index_note(syncer, "NOTE_DRIFT") == "processed"
    doc_path = cache_dir / "NOTE_DRIFT" / "document.md"
    doc_path.write_text("corrupted bundle bytes", encoding="utf-8")
    assert _get_status(client, syncer, "NOTE_DRIFT")["note_state"] == "stale"


def test_status_active_note_partial_index_snapshot_is_pending(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_PARTIAL", "Partial Note", "<p>Body.</p>")
    _index_note(syncer, "NOTE_PARTIAL")
    assert _get_status(client, syncer, "NOTE_PARTIAL")["note_state"] == "indexed"

    store.rows["NOTE_PARTIAL"]["fts_rows"] = []
    data = _get_status(client, syncer, "NOTE_PARTIAL")
    assert data["note_state"] == "pending_index"


def test_status_active_note_empty_and_heading_only(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_EMPTY", "Empty Note", "")
    _add_zotero_note(sqlite_path, 11, "NOTE_HEAD", "Heading Only", "<h1>Only heading</h1>")

    for key in ("NOTE_EMPTY", "NOTE_HEAD"):
        note = syncer.db.get_note_by_key(key)
        materialize_note_bundle(note, syncer, cache_dir)
        data = _get_status(client, syncer, key)
        assert data["note_state"] == "empty", key


def test_status_empty_bundle_with_residual_index_rows_is_stale(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_RESIDUAL", "Residual Note", "<p>Body first.</p>")
    _index_note(syncer, "NOTE_RESIDUAL")

    _update_note(sqlite_path, 10, "note", "")
    note = syncer.db.get_note_by_key("NOTE_RESIDUAL")
    materialize_note_bundle(note, syncer, cache_dir)
    assert store.rows.get("NOTE_RESIDUAL")

    data = _get_status(client, syncer, "NOTE_RESIDUAL")
    assert data["note_state"] == "stale"


def test_status_missing_bundle_and_metadata_with_residual_index_rows_is_stale(
    client, note_env
) -> None:
    syncer, cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_ORPHAN", "Orphan Note", "<p>Body.</p>")
    assert _index_note(syncer, "NOTE_ORPHAN") == "processed"
    assert store.rows.get("NOTE_ORPHAN")

    shutil.rmtree(cache_dir / "NOTE_ORPHAN")
    with sqlite3.connect(str(cache_dir / "conversion_meta.db")) as conn:
        conn.execute("DELETE FROM conversion_meta WHERE item_key = ?", ("NOTE_ORPHAN",))
        conn.commit()

    data = _get_status(client, syncer, "NOTE_ORPHAN")
    assert data["item_kind"] == "note"
    assert data["note_state"] == "stale"
    assert data["is_cached"] is False
    assert data["metadata"] is None
    assert data["markdown_path"] is None


def test_status_nonempty_bundle_with_zero_chunks_degrades_to_unknown(
    client, note_env, monkeypatch
) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_ZERO", "Zero Chunk", "<p>Substantive body.</p>")
    note = syncer.db.get_note_by_key("NOTE_ZERO")
    materialize_note_bundle(note, syncer, cache_dir)
    monkeypatch.setattr(
        "zocrates.rag.library_syncer.chunk_note_bundle_document", lambda *a, **k: []
    )

    data = _get_status(client, syncer, "NOTE_ZERO")
    assert data["item_kind"] == "note"
    assert data["note_state"] == "unknown"


def test_status_cached_note_with_null_metadata_still_returns_markdown_path(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_LEGACY", "Legacy Note", "<p>Body.</p>")
    item_dir = cache_dir / "NOTE_LEGACY"
    item_dir.mkdir(parents=True)
    (item_dir / "document.md").write_text("legacy bytes", encoding="utf-8")

    data = _get_status(client, syncer, "NOTE_LEGACY")

    assert data["item_kind"] == "note"
    assert data["is_cached"] is True
    assert data["metadata"] is None
    assert data["markdown_path"] == str(item_dir / "document.md")
    assert data["note_state"] == "stale"


def test_status_unreadable_bundle_bytes_degrade_to_unknown(client, note_env, monkeypatch) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_PERM", "Perm Note", "<p>Body.</p>")
    note = syncer.db.get_note_by_key("NOTE_PERM")
    materialize_note_bundle(note, syncer, cache_dir)
    doc_path = cache_dir / "NOTE_PERM" / "document.md"

    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self):
        if self == doc_path:
            raise PermissionError("permission denied reading note bundle")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)

    data = _get_status(client, syncer, "NOTE_PERM")

    assert data["item_kind"] == "note"
    assert data["note_state"] == "unknown"


def test_status_probe_failure_degrades_to_unknown(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_PROBE_ERR", "Probe Error", "<p>Body.</p>")
    note = syncer.db.get_note_by_key("NOTE_PROBE_ERR")
    materialize_note_bundle(note, syncer, cache_dir)
    store.fail_snapshot_for.add("NOTE_PROBE_ERR")

    data = _get_status(client, syncer, "NOTE_PROBE_ERR")

    assert data["item_kind"] == "note"
    assert data["note_state"] == "unknown"


def test_status_child_and_standalone_note_parent_fields(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_parent(sqlite_path, 1, "PARENT_KEY", "Parent Paper Title")
    _add_zotero_note(
        sqlite_path, 10, "NOTE_CHILD", "Child Note", "<p>Body.</p>", parent_item_id=1
    )
    _add_zotero_note(sqlite_path, 11, "NOTE_STANDALONE", "Standalone Note", "<p>Body.</p>")

    child = _get_status(client, syncer, "NOTE_CHILD")
    assert child["parent_title"] == "Parent Paper Title"
    assert child["parent_item_key"] == "PARENT_KEY"

    standalone = _get_status(client, syncer, "NOTE_STANDALONE")
    assert standalone["parent_title"] == ""
    assert standalone["parent_item_key"] == ""


def test_status_blank_note_title_falls_back_to_note(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_NOTITLE", "   ", "<p>Body.</p>")

    data = _get_status(client, syncer, "NOTE_NOTITLE")

    assert data["title"] == "Note"
    assert data["item_kind"] == "note"


def test_status_directly_trashed_note(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_TRASH", "Trashed Note", "<p>Body.</p>")
    _mark_deleted(sqlite_path, 10)

    data = _get_status(client, syncer, "NOTE_TRASH")

    assert data["item_kind"] == "note"
    assert data["is_trashed"] is True
    assert data["note_state"] == "trashed"
    assert data["title"] == "NOTE_TRASH"
    assert data["is_cached"] is False
    assert data["is_indexed"] is False
    assert data["attachments"] == []


def test_status_child_note_with_trashed_parent(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_parent(sqlite_path, 1, "PARENT_TRASH", "Parent Paper")
    _add_zotero_note(
        sqlite_path,
        10,
        "NOTE_CHILD_TRASH",
        "Child Trashed",
        "<p>Body.</p>",
        parent_item_id=1,
    )
    _mark_deleted(sqlite_path, 1)

    data = _get_status(client, syncer, "NOTE_CHILD_TRASH")

    assert data["item_kind"] == "note"
    assert data["is_trashed"] is True
    assert data["note_state"] == "trashed"
    assert data["attachments"] == []


def test_status_regular_item_kind_without_attachments(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_parent(sqlite_path, 1, "REG_ONLY", "Regular Item")

    data = _get_status(client, syncer, "REG_ONLY")

    assert data["item_kind"] == "regular"
    assert data["note_state"] is None
    assert data["attachments"] == []


def test_status_regular_item_kind_with_attachments_preserves_payload(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_parent(sqlite_path, 1, "REG_WITH_ATT", "Regular Item")
    _add_attachment(sqlite_path, 30, "ATT_ONE", parent_item_id=1)

    data = _get_status(client, syncer, "REG_WITH_ATT")

    assert data["item_kind"] == "regular"
    assert data["note_state"] is None
    assert data["item_key"] == "REG_WITH_ATT"
    assert data["title"] == "Regular Item"
    assert len(data["attachments"]) == 1
    attachment = data["attachments"][0]
    assert attachment["item_key"] == "ATT_ONE"
    assert attachment["parent_item_key"] == "REG_WITH_ATT"
    assert attachment["content_type"] == "application/pdf"
    assert attachment["is_cached"] is False
    assert attachment["is_indexed"] is False
    assert attachment["metadata"] is None
    assert attachment["failed_converters"] == {}


def test_status_annotation_item_kind_is_unknown(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_annotation_item(sqlite_path, 50, "ANNOT_ONE")

    data = _get_status(client, syncer, "ANNOT_ONE")

    assert data["item_kind"] == "unknown"
    assert data["note_state"] is None
    assert data["attachments"] == []
    assert data["item_key"] == "ANNOT_ONE"


def test_status_unknown_key_is_unknown_kind(client, note_env) -> None:
    syncer, _cache_dir, _sqlite_path, _store = note_env

    data = _get_status(client, syncer, "MISSING_KEY")

    assert data["item_kind"] == "unknown"
    assert data["note_state"] is None


def test_status_read_does_not_materialize_bundle_or_reconcile_index(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_CONTRACT", "Contract Note", "<p>Stable body.</p>")
    assert _index_note(syncer, "NOTE_CONTRACT") == "processed"

    doc_path = cache_dir / "NOTE_CONTRACT" / "document.md"
    doc_bytes = doc_path.read_bytes()
    with sqlite3.connect(str(cache_dir / "conversion_meta.db")) as conn:
        meta_before = conn.execute(
            "SELECT * FROM conversion_meta WHERE item_key = ?", ("NOTE_CONTRACT",)
        ).fetchall()
    ingest_before = len(store.ingest_calls)
    delete_before = len(store.delete_calls)
    bundle_dirs_before = sorted(p.name for p in cache_dir.iterdir() if p.is_dir())

    with patch.object(
        LibrarySyncer,
        "_sync_note_index",
        side_effect=AssertionError("must not be called"),
    ) as sync_spy:
        data = _get_status(client, syncer, "NOTE_CONTRACT")

    assert sync_spy.call_count == 0
    assert data["item_kind"] == "note"
    assert data["note_state"] == "indexed"
    assert doc_path.read_bytes() == doc_bytes
    with sqlite3.connect(str(cache_dir / "conversion_meta.db")) as conn:
        meta_after = conn.execute(
            "SELECT * FROM conversion_meta WHERE item_key = ?", ("NOTE_CONTRACT",)
        ).fetchall()
    assert meta_after == meta_before
    assert len(store.ingest_calls) == ingest_before
    assert len(store.delete_calls) == delete_before
    assert sorted(p.name for p in cache_dir.iterdir() if p.is_dir()) == bundle_dirs_before


def test_ingest_note_processed_then_skipped_unchanged(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_REFRESH", "Refresh Note", "<p>First version.</p>")

    first = _post_ingest(client, syncer, ["NOTE_REFRESH"])
    assert first["results"]["NOTE_REFRESH"] == "processed"
    assert _get_status(client, syncer, "NOTE_REFRESH")["note_state"] == "indexed"

    second = _post_ingest(client, syncer, ["NOTE_REFRESH"])
    assert second["results"]["NOTE_REFRESH"] == "skipped"

    _update_note(sqlite_path, 10, "note", "<p>Second version.</p>")
    assert _get_status(client, syncer, "NOTE_REFRESH")["note_state"] == "stale"
    third = _post_ingest(client, syncer, ["NOTE_REFRESH"])
    assert third["results"]["NOTE_REFRESH"] == "processed"
    assert _get_status(client, syncer, "NOTE_REFRESH")["note_state"] == "indexed"


def test_ingest_note_repairs_missing_metadata_while_snapshot_matches_returns_skipped(
    client, note_env
) -> None:
    syncer, cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_REPAIR", "Repair Note", "<p>Body.</p>")
    assert _index_note(syncer, "NOTE_REPAIR") == "processed"

    with sqlite3.connect(str(cache_dir / "conversion_meta.db")) as conn:
        conn.execute("DELETE FROM conversion_meta WHERE item_key = ?", ("NOTE_REPAIR",))
        conn.commit()
    assert syncer.processor.get_metadata("NOTE_REPAIR") is None

    result = _post_ingest(client, syncer, ["NOTE_REPAIR"])
    assert result["results"]["NOTE_REPAIR"] == "skipped"
    assert syncer.processor.get_metadata("NOTE_REPAIR") is not None
    assert _get_status(client, syncer, "NOTE_REPAIR")["note_state"] == "indexed"


def test_ingest_note_empty_clear_is_stable_on_second_refresh(client, note_env) -> None:
    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_CLEAR", "Clear Note", "<p>Body.</p>")
    assert _index_note(syncer, "NOTE_CLEAR") == "processed"

    _update_note(sqlite_path, 10, "note", "")
    first = _post_ingest(client, syncer, ["NOTE_CLEAR"])
    assert first["results"]["NOTE_CLEAR"] == "processed"
    status = _get_status(client, syncer, "NOTE_CLEAR")
    assert status["note_state"] == "empty"
    assert status["is_indexed"] is False

    second = _post_ingest(client, syncer, ["NOTE_CLEAR"])
    assert second["results"]["NOTE_CLEAR"] == "skipped"


def test_ingest_note_per_key_error_result(client, note_env) -> None:
    from unittest.mock import AsyncMock

    syncer, _cache_dir, sqlite_path, _store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_ERR", "Error Note", "<p>Body.</p>")

    with patch.object(syncer, "sync_item", new=AsyncMock(side_effect=RuntimeError("boom"))):
        result = _post_ingest(client, syncer, ["NOTE_ERR"])

    assert result["results"]["NOTE_ERR"].startswith("error:")
    assert "boom" in result["results"]["NOTE_ERR"]
