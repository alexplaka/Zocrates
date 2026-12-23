"""Unit tests for note bundle refresh on the startup sweep (Work Unit 2).

Verifies:
- Startup/full-sync staleness sweep refreshes note bundles on HTML, parent, or title drift.
- Missing bundles (including stray conversion_meta rows without a bundle) are materialized.
- Unchanged notes take the idempotent fast path with zero file churn.
- Per-note failures are isolated and never fail the sweep.
- Trashed notes are skipped; a missing Zotero DB degrades to zero counts.
- Notes whose parent item is trashed are skipped before materialization.
"""

import copy
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zocrates.rag.document_processor import DocumentProcessor, materialize_note_bundle
from zocrates.rag.library_syncer import (
    LibrarySyncer,
    build_expected_note_index_record,
    build_note_index_extra_metadata,
)
from zocrates.rag.zotero_db import ZoteroDB, ZoteroNote


class _FakeNoteStore:
    """Exact in-memory note store matching VectorStore snapshot/ingest semantics."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.ingest_calls: list[tuple] = []
        self.delete_calls: list[str] = []
        self.snapshot_calls: list[str] = []
        self.fail_snapshot_for: set[str] = set()
        self.fail_ingest_for: set[str] = set()
        self.fail_delete_for: set[str] = set()
        self.lock = threading.Lock()

    def get_all_item_keys(self) -> set[str]:
        return set(self.rows.keys())

    def get_note_index_snapshot(self, item_key: str) -> dict:
        self.snapshot_calls.append(item_key)
        with self.lock:
            if item_key in self.fail_snapshot_for:
                raise RuntimeError(f"snapshot read failed for {item_key}")
            return copy.deepcopy(
                self.rows.get(
                    item_key,
                    {"chroma_rows": [], "chunk_meta_rows": {}, "fts_rows": []},
                )
            )

    def ingest_note_document(self, item_key, item_id, chunks, extra_metadata=None):
        with self.lock:
            if item_key in self.fail_ingest_for:
                raise RuntimeError(f"ingest failed for {item_key}")
            self.ingest_calls.append((item_key, item_id, chunks, extra_metadata))
            expected = build_expected_note_index_record(
                item_key, item_id, chunks, extra_metadata or {}
            )
            self.rows[item_key] = {
                "chroma_rows": [
                    {
                        "id": chunk_id,
                        "text_sha256": row["text_sha256"],
                        "metadata": copy.deepcopy(row["metadata"]),
                    }
                    for chunk_id, row in expected["chroma_rows"].items()
                ],
                "chunk_meta_rows": copy.deepcopy(expected["chunk_meta_rows"]),
                "fts_rows": list(expected["fts_rows"]),
            }

    def delete_document(self, item_key: str) -> None:
        with self.lock:
            if item_key in self.fail_delete_for:
                raise RuntimeError(f"delete failed for {item_key}")
            self.delete_calls.append(item_key)
            self.rows.pop(item_key, None)

    def seed_note_rows(self, note: ZoteroNote, chunks) -> None:
        from zocrates.rag.document_processor import compose_note_bundle_document

        parts = compose_note_bundle_document(note)
        extra = build_note_index_extra_metadata(note, parts.title, parts.source_hash)
        self.ingest_note_document(note.note_key, note.note_id, chunks, extra)

_ZOTERO_SCHEMA = """
CREATE TABLE items (
    itemID INTEGER PRIMARY KEY,
    itemTypeID INTEGER,
    key TEXT,
    dateModified TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    clientDateModified TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, orderIndex INTEGER);
CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT);
CREATE TABLE itemTags (itemID INTEGER, tagID INTEGER);
CREATE TABLE tags (tagID INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER);
CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT, key TEXT);
CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, contentType TEXT, path TEXT);
CREATE TABLE itemNotes (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, note TEXT, title TEXT);
"""


def _init_mock_zotero_db(sqlite_path: Path) -> None:
    """Initialize a mock Zotero SQLite database with item types used by these tests."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.executescript(_ZOTERO_SCHEMA)
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (1, 'journalArticle')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (2, 'attachment')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (3, 'note')")
        conn.commit()


def _add_zotero_note(
    sqlite_path: Path,
    item_id: int,
    note_key: str,
    title: str,
    note_html: str,
    parent_item_id: int | None = None,
) -> None:
    """Insert or update a note record in the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 3, ?)",
            (item_id, note_key),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemNotes (itemID, parentItemID, note, title) "
            "VALUES (?, ?, ?, ?)",
            (item_id, parent_item_id, note_html, title),
        )
        conn.commit()


def _mark_deleted(sqlite_path: Path, item_id: int) -> None:
    """Mark an item as trashed in the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO deletedItems (itemID) VALUES (?)", (item_id,))
        conn.commit()


@pytest.fixture
def mock_syncer_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build an isolated syncer with a mock Zotero DB and a real DocumentProcessor."""
    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )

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

    store = _FakeNoteStore()
    store.fts_path = zotero_dir / "zocrates-data" / "fts_index.db"
    syncer.store = store

    return syncer, zotero_dir, cache_dir, sqlite_path


def test_startup_sweep_refreshes_edited_note_bundle(mock_syncer_environment):
    """An edited note's bundle is refreshed by the startup sweep."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_EDIT",
        title="Research Note",
        note_html="<p>First version body.</p>",
    )

    first = syncer.sync_metadata_staleness()
    assert first["notes_refreshed"] == 1
    assert first["notes_indexed"] == 1
    doc_path = cache_dir / "NOTE_EDIT" / "document.md"
    assert "First version body." in doc_path.read_text(encoding="utf-8")

    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_EDIT",
        title="Research Note",
        note_html="<p>Second version body with additional text.</p>",
    )

    res = syncer.sync_metadata_staleness()
    assert res["notes_refreshed"] == 1
    assert res["notes_errored"] == 0
    assert res["notes_indexed"] == 1
    assert "Second version body with additional text." in doc_path.read_text(encoding="utf-8")


def test_startup_sweep_refreshes_reparented_note_bundle(mock_syncer_environment):
    """Re-parenting a note with identical HTML refreshes the bundle on the startup sweep."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT INTO items (itemID, itemTypeID, key) VALUES (1, 1, 'PARENT_KEY')")
        conn.commit()

    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_REPARENT",
        title="Reparented Note",
        note_html="<p>Stable note body.</p>",
        parent_item_id=None,
    )

    first = syncer.sync_metadata_staleness()
    assert first["notes_refreshed"] == 1
    assert first["notes_indexed"] == 1
    doc_path = cache_dir / "NOTE_REPARENT" / "document.md"
    assert 'parent_item_key: ""' in doc_path.read_text(encoding="utf-8")
    assert syncer.processor.get_metadata("NOTE_REPARENT")["parent_item_key"] is None

    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_REPARENT",
        title="Reparented Note",
        note_html="<p>Stable note body.</p>",
        parent_item_id=1,
    )

    res = syncer.sync_metadata_staleness()
    assert res["notes_refreshed"] == 1
    assert res["notes_errored"] == 0
    assert res["notes_indexed"] == 1
    assert 'parent_item_key: "PARENT_KEY"' in doc_path.read_text(encoding="utf-8")
    assert syncer.processor.get_metadata("NOTE_REPARENT")["parent_item_key"] == "PARENT_KEY"


def test_startup_sweep_materializes_missing_note_bundle(mock_syncer_environment):
    """Missing bundles are created, including when a current conversion_meta row has no document.md."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_MISSING",
        title="Unbundled Note",
        note_html="<p>Never materialized body.</p>",
    )
    _add_zotero_note(
        sqlite_path,
        item_id=11,
        note_key="NOTE_STRAY",
        title="Stray Metadata Note",
        note_html="<p>Stray metadata body.</p>",
    )

    # Materialize NOTE_STRAY once, then delete its document.md while keeping the
    # current conversion_meta row so the existence guard is exercised.
    stray_note = next(n for n in syncer.db.get_all_notes() if n.note_key == "NOTE_STRAY")
    materialize_note_bundle(stray_note, syncer)
    stray_doc = cache_dir / "NOTE_STRAY" / "document.md"
    assert stray_doc.exists()
    stray_doc.unlink()
    assert not (cache_dir / "NOTE_MISSING" / "document.md").exists()

    res = syncer.sync_metadata_staleness()
    assert res["notes_refreshed"] == 2
    assert res["notes_errored"] == 0
    assert res["notes_indexed"] == 2
    assert "Never materialized body." in (cache_dir / "NOTE_MISSING" / "document.md").read_text(
        encoding="utf-8"
    )
    assert stray_doc.exists()
    assert "Stray metadata body." in stray_doc.read_text(encoding="utf-8")


def test_startup_sweep_skips_unchanged_notes(mock_syncer_environment):
    """A second sweep skips every unchanged note with zero file churn."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_A",
        title="Note A",
        note_html="<p>Note A body.</p>",
        parent_item_id=1,
    )
    _add_zotero_note(
        sqlite_path,
        item_id=11,
        note_key="NOTE_B",
        title="Note B",
        note_html="<p>Note B body.</p>",
    )

    first = syncer.sync_metadata_staleness()
    assert first["notes_refreshed"] == 2
    assert first["notes_indexed"] == 2
    doc_a = cache_dir / "NOTE_A" / "document.md"
    doc_b = cache_dir / "NOTE_B" / "document.md"
    mtime_a = doc_a.stat().st_mtime_ns
    mtime_b = doc_b.stat().st_mtime_ns

    second = syncer.sync_metadata_staleness()
    assert second["notes_refreshed"] == 0
    assert second["notes_skipped"] == 2
    assert second["notes_errored"] == 0
    assert second["notes_indexed"] == 0
    assert second["notes_index_skipped"] == 2
    assert len(syncer.store.ingest_calls) == 2
    assert doc_a.stat().st_mtime_ns == mtime_a
    assert doc_b.stat().st_mtime_ns == mtime_b


def test_startup_sweep_isolates_note_failures(mock_syncer_environment, monkeypatch):
    """A failure on one note is isolated and never fails the sweep."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_GOOD",
        title="Good Note",
        note_html="<p>Good note body.</p>",
    )
    _add_zotero_note(
        sqlite_path,
        item_id=11,
        note_key="NOTE_BAD",
        title="Bad Note",
        note_html="<p>Bad note body.</p>",
    )

    original = materialize_note_bundle

    def _flaky_materialize(note, syncer_arg, cache_dir_arg=None, *, parts=None):
        if note.note_key == "NOTE_BAD":
            raise RuntimeError("simulated materialize failure")
        return original(note, syncer_arg, cache_dir_arg, parts=parts)

    # refresh_note_bundles resolves materialize_note_bundle via the module-level
    # import in library_syncer, so patching that binding injects the failure.
    monkeypatch.setattr("zocrates.rag.library_syncer.materialize_note_bundle", _flaky_materialize)

    res = syncer.sync_metadata_staleness()

    assert res["notes_refreshed"] == 1
    assert res["notes_errored"] == 1
    assert res["notes_indexed"] == 1
    assert res["notes_index_errored"] == 0
    assert (cache_dir / "NOTE_GOOD" / "document.md").exists()
    assert not (cache_dir / "NOTE_BAD" / "document.md").exists()
    assert [call[0] for call in syncer.store.ingest_calls] == ["NOTE_GOOD"]


def test_startup_sweep_skips_trashed_notes_and_missing_db(mock_syncer_environment):
    """Trashed notes are ignored, and a missing Zotero DB yields zero counts without raising."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_LIVE",
        title="Live Note",
        note_html="<p>Live note body.</p>",
    )
    _add_zotero_note(
        sqlite_path,
        item_id=11,
        note_key="NOTE_TRASHED",
        title="Trashed Note",
        note_html="<p>Trashed note body.</p>",
    )
    _mark_deleted(sqlite_path, 11)

    res = syncer.sync_metadata_staleness()
    assert res["notes_refreshed"] == 1
    assert res["notes_indexed"] == 1
    assert (cache_dir / "NOTE_LIVE" / "document.md").exists()
    assert not (cache_dir / "NOTE_TRASHED").exists()

    syncer.db = None
    res_no_db = syncer.sync_metadata_staleness()
    assert res_no_db["notes_refreshed"] == 0
    assert res_no_db["notes_skipped"] == 0
    assert res_no_db["notes_errored"] == 0
    assert res_no_db["notes_indexed"] == 0
    assert res_no_db["notes_cleared"] == 0
    assert res_no_db["notes_index_skipped"] == 0
    assert res_no_db["notes_index_errored"] == 0
    assert syncer.refresh_note_bundles() == {
        "refreshed": 0,
        "skipped": 0,
        "errored": 0,
        "indexed": 0,
        "cleared": 0,
        "index_skipped": 0,
        "index_errored": 0,
    }


def test_startup_sweep_skips_notes_under_trashed_parent(mock_syncer_environment):
    """A note whose parent item is trashed is skipped before materialization."""
    syncer, zotero_dir, cache_dir, sqlite_path = mock_syncer_environment
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT INTO items (itemID, itemTypeID, key) VALUES (1, 1, 'TRASHED_PARENT')"
        )
        conn.commit()

    _add_zotero_note(
        sqlite_path,
        item_id=10,
        note_key="NOTE_LIVE",
        title="Live Note",
        note_html="<p>Live note body.</p>",
    )
    _add_zotero_note(
        sqlite_path,
        item_id=11,
        note_key="NOTE_ORPHAN_CHILD",
        title="Trashed Parent Note",
        note_html="<p>Note under a trashed parent.</p>",
        parent_item_id=1,
    )
    _mark_deleted(sqlite_path, 1)

    res = syncer.sync_metadata_staleness()
    assert res["notes_refreshed"] == 1
    assert res["notes_skipped"] == 0
    assert res["notes_errored"] == 0
    assert res["notes_indexed"] == 1
    assert "orphans_cleaned" not in res
    assert (cache_dir / "NOTE_LIVE" / "document.md").exists()
    assert not (cache_dir / "NOTE_ORPHAN_CHILD").exists()
    assert syncer.processor.get_metadata("NOTE_ORPHAN_CHILD") is None


# ---------------------------------------------------------------------------
# Startup sweep note re-index additions (Work Unit 3)
# ---------------------------------------------------------------------------


def test_startup_sweep_edit_reindexes_note_chunks(mock_syncer_environment):
    """Editing a note's HTML on the startup sweep refreshes bundle and index rows."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_EDIT", "Sweep Edit", "<p>First swphrase.</p>")
    first = syncer.sync_metadata_staleness()
    assert first["notes_refreshed"] == 1
    assert first["notes_indexed"] == 1
    snap1 = syncer.store.get_note_index_snapshot("SW_EDIT")
    assert snap1["chroma_rows"]

    _add_zotero_note(sqlite_path, 10, "SW_EDIT", "Sweep Edit", "<p>Second newphrase.</p>")
    second = syncer.sync_metadata_staleness()
    assert second["notes_refreshed"] == 1
    assert second["notes_indexed"] == 1
    snap2 = syncer.store.get_note_index_snapshot("SW_EDIT")
    assert snap2["chroma_rows"] != snap1["chroma_rows"]
    assert snap2["chunk_meta_rows"]["SW_EDIT::0"]["chunk_type"] == "text"


def test_startup_sweep_second_run_skips_index_with_zero_store_writes(mock_syncer_environment):
    """Second startup sweep skips both bundle refresh and note index writes."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_SKIP", "Sweep Skip", "<p>Stable body.</p>")
    first = syncer.sync_metadata_staleness()
    assert first["notes_indexed"] == 1
    ingest_count = len(syncer.store.ingest_calls)
    snapshot_calls = len(syncer.store.snapshot_calls)

    second = syncer.sync_metadata_staleness()
    assert second["notes_refreshed"] == 0
    assert second["notes_skipped"] == 1
    assert second["notes_indexed"] == 0
    assert second["notes_index_skipped"] == 1
    assert len(syncer.store.ingest_calls) == ingest_count
    assert len(syncer.store.snapshot_calls) == snapshot_calls + 1


def test_startup_sweep_legacy_note_reindexes_once_and_skips_after(mock_syncer_environment):
    """A legacy note row missing note metadata reindexes once, then skips."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_LEGACY", "Legacy", "<p>Legacy body.</p>")
    note = syncer.db.get_note_by_key("SW_LEGACY")
    materialize_note_bundle(note, syncer)
    syncer.store.rows["SW_LEGACY"] = {
        "chroma_rows": [
            {"id": "SW_LEGACY::0", "text_sha256": "old", "metadata": {"item_key": "SW_LEGACY"}}
        ],
        "chunk_meta_rows": {"SW_LEGACY::0": {"chunk_id": "SW_LEGACY::0", "item_key": "SW_LEGACY"}},
        "fts_rows": [("SW_LEGACY::0", "SW_LEGACY", "old")],
    }
    first = syncer.sync_metadata_staleness()
    assert first["notes_skipped"] == 1
    assert first["notes_indexed"] == 1
    assert len(syncer.store.ingest_calls) == 1
    second = syncer.sync_metadata_staleness()
    assert second["notes_indexed"] == 0
    assert second["notes_index_skipped"] == 1
    assert len(syncer.store.ingest_calls) == 1


def test_startup_sweep_bundle_failure_preserves_old_index_rows(
    mock_syncer_environment, monkeypatch
):
    """Bundle materialization failure on the sweep preserves previously indexed rows."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_FAIL", "Sweep Fail", "<p>Old indexed body.</p>")
    assert syncer.sync_metadata_staleness()["notes_indexed"] == 1
    old_rows = syncer.store.rows["SW_FAIL"]
    ingest_count = len(syncer.store.ingest_calls)

    _add_zotero_note(sqlite_path, 10, "SW_FAIL", "Sweep Fail", "<p>New failed body.</p>")

    def _fail(*args, **kwargs):
        raise RuntimeError("sweep materialize failure")

    monkeypatch.setattr("zocrates.rag.library_syncer.materialize_note_bundle", _fail)
    res = syncer.sync_metadata_staleness()
    assert res["notes_errored"] == 1
    assert res["notes_index_errored"] == 0
    assert syncer.store.rows["SW_FAIL"] == old_rows
    assert len(syncer.store.ingest_calls) == ingest_count


def test_startup_sweep_cancellation_stops_remaining_notes(mock_syncer_environment):
    """Cancellation during initial note reindex leaves remaining notes untouched."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_C1", "Cancel One", "<p>Cancel one body.</p>")
    _add_zotero_note(sqlite_path, 11, "SW_C2", "Cancel Two", "<p>Cancel two body.</p>")
    polls = {"count": 0}

    def cancel_check() -> bool:
        polls["count"] += 1
        return polls["count"] > 2

    res = syncer.sync_metadata_staleness(cancel_check=cancel_check)
    assert res["notes_refreshed"] == 1
    assert res["notes_indexed"] == 1
    assert (cache_dir / "SW_C1" / "document.md").exists()
    assert not (cache_dir / "SW_C2" / "document.md").exists()
    assert "SW_C2" not in syncer.store.rows

    resumed = syncer.sync_metadata_staleness()
    assert resumed["notes_refreshed"] == 1
    assert resumed["notes_indexed"] == 1
    assert "SW_C2" in syncer.store.rows


def test_startup_sweep_purge_race_no_resurrection(mock_syncer_environment, monkeypatch):
    """A purged/inactive note is skipped by the sweep and its rows are not resurrected."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(sqlite_path, 10, "SW_PURGE", "Purge Race", "<p>Purge body.</p>")
    assert syncer.sync_metadata_staleness()["notes_indexed"] == 1
    stale_note = syncer.db.get_note_by_key("SW_PURGE")
    _mark_deleted(sqlite_path, 10)
    syncer.purge_item("SW_PURGE", regenerate_index=False)
    assert "SW_PURGE" not in syncer.store.rows
    assert not (cache_dir / "SW_PURGE").exists()

    # Simulate a sweep that pre-fetched the note list before purge.
    monkeypatch.setattr(syncer.db, "get_all_notes", lambda: [stale_note])
    res = syncer.refresh_note_bundles()
    assert res["indexed"] == 0
    assert "SW_PURGE" not in syncer.store.rows
    assert not (cache_dir / "SW_PURGE").exists()


def test_startup_sweep_graph_free_and_forwards_changed_keys(
    mock_syncer_environment, monkeypatch
):
    """Startup sweep performs no graph evaluation and forwards changed_keys_out only for processed notes."""
    syncer, _, cache_dir, sqlite_path = mock_syncer_environment
    _add_zotero_note(
        sqlite_path, 10, "SW_GRAPH_FREE", "Graph Free", "<p>Initial graph-free body.</p>"
    )

    evaluated: list[str] = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges",
        lambda key, *args, **kwargs: evaluated.append(key) or [],
    )

    changed: set[str] = set()
    first = syncer.sync_metadata_staleness(changed_keys_out=changed)
    assert first["notes_indexed"] == 1
    assert changed == {"SW_GRAPH_FREE"}
    assert evaluated == []

    changed_second: set[str] = set()
    second = syncer.sync_metadata_staleness(changed_keys_out=changed_second)
    assert second["notes_index_skipped"] == 1
    assert changed_second == set()
    assert evaluated == []

    # A later edit is raw processed and recorded, still without graph side effects.
    _add_zotero_note(
        sqlite_path,
        10,
        "SW_GRAPH_FREE",
        "Graph Free",
        "<p>Edited graph-free body with extra words.</p>",
    )
    changed_third: set[str] = set()
    third = syncer.sync_metadata_staleness(changed_keys_out=changed_third)
    assert third["notes_indexed"] == 1
    assert changed_third == {"SW_GRAPH_FREE"}
    assert evaluated == []
