"""Unit tests for note bundle refresh on the startup sweep (Work Unit 2).

Verifies:
- Startup/full-sync staleness sweep refreshes note bundles on HTML, parent, or title drift.
- Missing bundles (including stray conversion_meta rows without a bundle) are materialized.
- Unchanged notes take the idempotent fast path with zero file churn.
- Per-note failures are isolated and never fail the sweep.
- Trashed notes are skipped; a missing Zotero DB degrades to zero counts.
- Notes whose parent item is trashed are skipped before materialization.
"""

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zocrates.rag.document_processor import DocumentProcessor, materialize_note_bundle
from zocrates.rag.library_syncer import LibrarySyncer
from zocrates.rag.zotero_db import ZoteroDB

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

    mock_store = MagicMock()
    mock_store.fts_path = zotero_dir / "zocrates-data" / "fts_index.db"
    mock_store.get_all_item_keys.return_value = set()
    syncer.store = mock_store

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
    doc_a = cache_dir / "NOTE_A" / "document.md"
    doc_b = cache_dir / "NOTE_B" / "document.md"
    mtime_a = doc_a.stat().st_mtime_ns
    mtime_b = doc_b.stat().st_mtime_ns

    second = syncer.sync_metadata_staleness()
    assert second["notes_refreshed"] == 0
    assert second["notes_skipped"] == 2
    assert second["notes_errored"] == 0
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

    def _flaky_materialize(note, syncer_arg, cache_dir_arg=None):
        if note.note_key == "NOTE_BAD":
            raise RuntimeError("simulated materialize failure")
        return original(note, syncer_arg, cache_dir_arg)

    # refresh_note_bundles resolves materialize_note_bundle via the module-level
    # import in library_syncer, so patching that binding injects the failure.
    monkeypatch.setattr("zocrates.rag.library_syncer.materialize_note_bundle", _flaky_materialize)

    res = syncer.sync_metadata_staleness()

    assert res["notes_refreshed"] == 1
    assert res["notes_errored"] == 1
    assert (cache_dir / "NOTE_GOOD" / "document.md").exists()
    assert not (cache_dir / "NOTE_BAD" / "document.md").exists()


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
    assert (cache_dir / "NOTE_LIVE" / "document.md").exists()
    assert not (cache_dir / "NOTE_TRASHED").exists()

    syncer.db = None
    res_no_db = syncer.sync_metadata_staleness()
    assert res_no_db["notes_refreshed"] == 0
    assert res_no_db["notes_skipped"] == 0
    assert res_no_db["notes_errored"] == 0
    assert syncer.refresh_note_bundles() == {"refreshed": 0, "skipped": 0, "errored": 0}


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
    assert "orphans_cleaned" not in res
    assert (cache_dir / "NOTE_LIVE" / "document.md").exists()
    assert not (cache_dir / "NOTE_ORPHAN_CHILD").exists()
    assert syncer.processor.get_metadata("NOTE_ORPHAN_CHILD") is None
