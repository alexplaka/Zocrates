"""Boundary tests for note exclusion from batch indexing and conversion status.

Notes are materialized and reconciled by the sync/startup sweep and direct note
ingestion; ``/batch-index`` has no note indexing path and skips explicit note
keys, and ``/library/conversion-status`` is attachment-oriented.
"""

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_api_endpoints import parse_sse_events
from zocrates.config import get_auth_token
from zocrates.fast_api_app import app
from zocrates.rag.zotero_db import ZoteroDB


_ZOTERO_TEST_SCHEMA = """
CREATE TABLE items (itemID INTEGER PRIMARY KEY, itemTypeID INTEGER, key TEXT);
CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, contentType TEXT, path TEXT);
CREATE TABLE itemNotes (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, note TEXT, title TEXT);
"""


def _init_zotero_db(sqlite_path: Path) -> None:
    """Initialize a minimal Zotero SQLite database for batch-index tests."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.executescript(_ZOTERO_TEST_SCHEMA)
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (1, 'journalArticle')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (2, 'attachment')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (3, 'note')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (1, 'title')")
        conn.commit()


def _add_regular_item(sqlite_path: Path, item_id: int, key: str, title: str) -> None:
    """Insert a regular (non-attachment, non-note) Zotero item."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT INTO items (itemID, itemTypeID, key) VALUES (?, 1, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)",
            (item_id, title),
        )
        conn.execute(
            "INSERT INTO itemData (itemID, fieldID, valueID) VALUES (?, 1, ?)",
            (item_id, item_id),
        )
        conn.commit()


def _add_attachment(
    sqlite_path: Path,
    item_id: int,
    key: str,
    parent_item_id: int | None,
    path: Path,
) -> None:
    """Insert a file attachment row for the given parent (or standalone)."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT INTO items (itemID, itemTypeID, key) VALUES (?, 2, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT INTO itemAttachments (itemID, parentItemID, contentType, path) "
            "VALUES (?, ?, 'application/pdf', ?)",
            (item_id, parent_item_id, str(path)),
        )
        conn.commit()


def _add_note(
    sqlite_path: Path,
    item_id: int,
    key: str,
    *,
    title: str = "Research Note",
    html: str = "<p>Note body.</p>",
    parent_item_id: int | None = None,
) -> None:
    """Insert a Zotero note row with optional parent."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT INTO items (itemID, itemTypeID, key) VALUES (?, 3, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT INTO itemNotes (itemID, parentItemID, note, title) VALUES (?, ?, ?, ?)",
            (item_id, parent_item_id, html, title),
        )
        conn.commit()


def _mark_deleted(sqlite_path: Path, item_id: int) -> None:
    """Mark an item as trashed in ``deletedItems``."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO deletedItems (itemID) VALUES (?)", (item_id,))
        conn.commit()


def _write_bundle(cache_dir: Path, key: str, content: str) -> Path:
    """Write a cached ``document.md`` bundle and return its path."""
    item_dir = cache_dir / key
    item_dir.mkdir(parents=True, exist_ok=True)
    md_path = item_dir / "document.md"
    md_path.write_text(content, encoding="utf-8")
    return md_path


def _make_syncer(db: ZoteroDB, cache_dir: Path) -> MagicMock:
    """Build a MagicMock syncer whose database is a real ZoteroDB."""
    syncer = MagicMock()
    syncer.db = db
    syncer.processor = MagicMock()
    syncer.processor.cache_dir = cache_dir
    syncer.store = MagicMock()
    return syncer


class _SnapshotStore:
    """Store double with sentinel index rows that fails on any mutation call."""

    def __init__(self) -> None:
        self.chroma_rows = [("NOTE_ACTIVE:0", "hash-note-0")]
        self.fts_rows = [("NOTE_ACTIVE:0", "NOTE_ACTIVE", "hash-note-0")]

    def snapshot(self) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        return (list(self.chroma_rows), list(self.fts_rows))

    def ingest_document(self, *args, **kwargs) -> None:
        raise AssertionError("/batch-index must not generic-ingest a note")

    def ingest_note_document(self, *args, **kwargs) -> None:
        raise AssertionError("/batch-index must not ingest a note")

    def delete_document(self, *args, **kwargs) -> None:
        raise AssertionError("/batch-index must not delete note index rows")


@pytest.fixture(autouse=True)
def reset_sse_app_status():
    """Reset sse_starlette AppStatus.should_exit_event before each test."""
    import sse_starlette.sse

    sse_starlette.sse.AppStatus.should_exit_event = None
    yield
    sse_starlette.sse.AppStatus.should_exit_event = None


@pytest.fixture
def client():
    return TestClient(app, headers={"Authorization": f"Bearer {get_auth_token()}"})


@pytest.fixture
def zotero_env(tmp_path: Path):
    """Create a temporary Zotero database, storage directory, and corpus cache."""
    zotero_dir = tmp_path / "zotero"
    storage_dir = zotero_dir / "storage"
    storage_dir.mkdir(parents=True)
    sqlite_path = zotero_dir / "zotero.sqlite"
    _init_zotero_db(sqlite_path)
    cache_dir = tmp_path / "corpus"
    cache_dir.mkdir()
    return ZoteroDB(sqlite_path, storage_dir), cache_dir, sqlite_path, tmp_path


def test_is_note_key_covers_active_and_trashed_notes_only(zotero_env) -> None:
    """is_note_key returns True for active and trashed notes and False otherwise."""
    db, _cache_dir, sqlite_path, tmp_path = zotero_env
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 test")
    _add_regular_item(sqlite_path, 1, "PARENT_KEY", "Parent Paper")
    _add_attachment(sqlite_path, 2, "ATT_KEY", 1, pdf_path)
    _add_note(sqlite_path, 3, "NOTE_ACTIVE")
    _add_note(sqlite_path, 4, "NOTE_TRASHED")
    _mark_deleted(sqlite_path, 4)
    _add_regular_item(sqlite_path, 5, "PARENT_TRASHED", "Trashed Parent")
    _add_note(sqlite_path, 6, "NOTE_CHILD_OF_TRASHED", parent_item_id=5)
    _mark_deleted(sqlite_path, 5)

    assert db.is_note_key("NOTE_ACTIVE") is True
    assert db.is_note_key("NOTE_TRASHED") is True
    assert db.is_note_key("NOTE_CHILD_OF_TRASHED") is True
    assert db.get_note_by_key("NOTE_TRASHED") is None
    assert db.is_note_key("ATT_KEY") is False
    assert db.is_note_key("PARENT_KEY") is False
    assert db.is_note_key("UNKNOWN_KEY") is False
    assert db.is_note_key("") is False


def test_batch_index_skips_explicit_note_key(client, zotero_env) -> None:
    """An explicit active note key yields zero targets and leaves bundle/index untouched."""
    db, cache_dir, sqlite_path, _tmp_path = zotero_env
    _add_note(sqlite_path, 10, "NOTE_ACTIVE", title="Active Note")
    bundle_path = _write_bundle(cache_dir, "NOTE_ACTIVE", "# Note\n\nDo not generic-index.")
    original_bytes = bundle_path.read_bytes()
    syncer = _make_syncer(db, cache_dir)
    store = _SnapshotStore()
    syncer.store = store
    before_snapshot = store.snapshot()

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer), \
         patch("zocrates.rag.chunker.chunk_markdown") as mock_chunk:
        res = client.post("/batch-index", json={"keys": ["NOTE_ACTIVE"]})

    assert res.status_code == 200
    events = parse_sse_events(res.text)
    assert [event["event"] for event in events] == ["batch_start", "batch_complete"]
    assert events[0]["data"]["total"] == 0
    assert events[1]["data"] == {
        "total": 0,
        "processed": 0,
        "failed": 0,
        "failed_items": [],
    }
    mock_chunk.assert_not_called()
    assert store.snapshot() == before_snapshot
    assert bundle_path.read_bytes() == original_bytes


def test_batch_index_skips_trashed_note_residual_bundle(client, zotero_env) -> None:
    """A trashed note with a leftover cached bundle is skipped by /batch-index."""
    db, cache_dir, sqlite_path, _tmp_path = zotero_env
    _add_note(sqlite_path, 11, "NOTE_TRASHED", title="Trashed Note")
    _mark_deleted(sqlite_path, 11)
    assert db.get_note_by_key("NOTE_TRASHED") is None
    bundle_path = _write_bundle(cache_dir, "NOTE_TRASHED", "# Trashed note\n\nResidual.")
    original_bytes = bundle_path.read_bytes()
    syncer = _make_syncer(db, cache_dir)

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer), \
         patch("zocrates.rag.chunker.chunk_markdown") as mock_chunk:
        res = client.post("/batch-index", json={"keys": ["NOTE_TRASHED"]})

    assert res.status_code == 200
    events = parse_sse_events(res.text)
    assert [event["event"] for event in events] == ["batch_start", "batch_complete"]
    assert events[0]["data"]["total"] == 0
    assert events[1]["data"]["total"] == 0
    assert events[1]["data"]["failed"] == 0
    mock_chunk.assert_not_called()
    syncer.store.ingest_document.assert_not_called()
    syncer.store.ingest_note_document.assert_not_called()
    assert bundle_path.read_bytes() == original_bytes


def test_batch_index_all_pending_ignores_residual_note_bundles(client, zotero_env) -> None:
    """all_pending indexes pending attachments only, ignoring residual note bundles."""
    db, cache_dir, sqlite_path, tmp_path = zotero_env
    _add_regular_item(sqlite_path, 40, "PARENT_ALL", "Parent All Pending")
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 test")
    _add_attachment(sqlite_path, 41, "ATT_PENDING", 40, pdf_path)
    _add_note(sqlite_path, 42, "NOTE_RESIDUAL", parent_item_id=40, title="Residual Note")
    _write_bundle(cache_dir, "ATT_PENDING", "# Attachment\n\nPending body.")
    note_bundle = _write_bundle(cache_dir, "NOTE_RESIDUAL", "# Note\n\nDo not index.")
    note_bytes = note_bundle.read_bytes()
    syncer = _make_syncer(db, cache_dir)
    syncer.processor.get_all_metadata.return_value = {
        "ATT_PENDING": {"converter_id": "docling_local", "char_count": 4000},
        "NOTE_RESIDUAL": {"converter_id": "markitdown", "char_count": 120},
    }
    syncer.store.get_all_ingested_item_keys.return_value = set()

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer), \
         patch("zocrates.fast_api_app._dispatch_edge_evaluation"), \
         patch("zocrates.rag.library_syncer.supersede_metadata_bundle_if_needed"):
        res = client.post("/batch-index", json={"all_pending": True})

    assert res.status_code == 200
    events = parse_sse_events(res.text)
    item_starts = [event["data"] for event in events if event["event"] == "item_start"]
    item_successes = [event["data"] for event in events if event["event"] == "item_success"]
    batch_complete = next(
        event["data"] for event in events if event["event"] == "batch_complete"
    )
    assert [item["key"] for item in item_starts] == ["ATT_PENDING"]
    assert [item["key"] for item in item_successes] == ["ATT_PENDING"]
    assert batch_complete["total"] == 1
    assert batch_complete["processed"] == 1
    assert batch_complete["failed"] == 0
    syncer.store.ingest_document.assert_called_once()
    assert syncer.store.ingest_document.call_args.args[0] == "ATT_PENDING"
    syncer.store.ingest_note_document.assert_not_called()
    assert note_bundle.read_bytes() == note_bytes


def test_batch_index_parent_key_expansion_remains_attachment_only(client, zotero_env) -> None:
    """Parent-key expansion indexes cached attachments and never adds child notes."""
    db, cache_dir, sqlite_path, tmp_path = zotero_env
    _add_regular_item(sqlite_path, 20, "PARENT_ITEM", "Parent Paper")
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 test")
    _add_attachment(sqlite_path, 21, "ATT_PDF", 20, pdf_path)
    _add_note(sqlite_path, 22, "NOTE_CHILD", parent_item_id=20)
    _write_bundle(cache_dir, "ATT_PDF", "# Attachment\n\nAttachment body.")
    note_bundle = _write_bundle(cache_dir, "NOTE_CHILD", "# Child note\n\nUntouched.")
    note_bytes = note_bundle.read_bytes()
    syncer = _make_syncer(db, cache_dir)

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer), \
         patch("zocrates.fast_api_app._dispatch_edge_evaluation"):
        res = client.post("/batch-index", json={"keys": ["PARENT_ITEM"]})

    assert res.status_code == 200
    events = parse_sse_events(res.text)
    item_starts = [event["data"] for event in events if event["event"] == "item_start"]
    item_successes = [event["data"] for event in events if event["event"] == "item_success"]
    batch_complete = next(
        event["data"] for event in events if event["event"] == "batch_complete"
    )
    assert [item["key"] for item in item_starts] == ["ATT_PDF"]
    assert [item["key"] for item in item_successes] == ["ATT_PDF"]
    assert batch_complete["total"] == 1
    assert batch_complete["processed"] == 1
    assert batch_complete["failed"] == 0
    syncer.store.ingest_document.assert_called_once()
    assert syncer.store.ingest_document.call_args.args[0] == "ATT_PDF"
    syncer.store.ingest_note_document.assert_not_called()
    syncer.processor.update_indexed_at.assert_called_once_with("ATT_PDF")
    assert note_bundle.read_bytes() == note_bytes


def test_library_conversion_status_remains_attachment_only(client, zotero_env) -> None:
    """Conversion status counts attachments only even when stale note metadata exists."""
    db, cache_dir, sqlite_path, tmp_path = zotero_env
    _add_regular_item(sqlite_path, 30, "PARENT_STATUS", "Parent Paper")
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 test")
    _add_attachment(sqlite_path, 31, "ATT_ACTUAL", 30, pdf_path)
    _add_note(sqlite_path, 32, "NOTE_STALE", parent_item_id=30)
    _add_note(sqlite_path, 33, "NOTE_TRASHED")
    _mark_deleted(sqlite_path, 33)

    syncer = _make_syncer(db, cache_dir)
    syncer.processor.get_all_metadata.return_value = {
        "ATT_ACTUAL": {"converter_id": "docling_local", "char_count": 4000},
        "NOTE_STALE": {"converter_id": "markitdown", "char_count": 200},
    }
    syncer.store.get_all_ingested_item_keys.return_value = set()

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer):
        res = client.get("/library/conversion-status")

    assert res.status_code == 200
    data = res.json()
    assert data["total_documents"] == 1
    assert data["converted_count"] == 1
    assert data["indexed_count"] == 0
    assert data["pending_index_count"] == 1
    assert data["unconverted_count"] == 0
    assert [item["key"] for item in data["pending_index_items"]] == ["ATT_ACTUAL"]
    assert all(
        item["key"] not in {"NOTE_STALE", "NOTE_TRASHED"}
        for item in data["pending_index_items"] + data["unconverted_items"]
    )


def test_batch_index_attachment_supersede_uses_target_parent(client, zotero_env) -> None:
    """Each attachment target supersedes its own parent and standalone targets do not."""
    db, cache_dir, sqlite_path, tmp_path = zotero_env
    _add_regular_item(sqlite_path, 1, "PARENT_A", "Parent A")
    _add_regular_item(sqlite_path, 2, "PARENT_B", "Parent B")
    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    pdf_s = tmp_path / "standalone.pdf"
    for pdf in (pdf_a, pdf_b, pdf_s):
        pdf.write_bytes(b"%PDF-1.4 test")
    _add_attachment(sqlite_path, 11, "ATT_A", 1, pdf_a)
    _add_attachment(sqlite_path, 12, "ATT_B", 2, pdf_b)
    _add_attachment(sqlite_path, 13, "ATT_STANDALONE", None, pdf_s)
    for key in ("ATT_A", "ATT_B", "ATT_STANDALONE"):
        _write_bundle(cache_dir, key, f"# {key}\n\nAttachment body.")
    syncer = _make_syncer(db, cache_dir)

    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer), \
         patch("zocrates.fast_api_app._dispatch_edge_evaluation"), \
         patch("zocrates.rag.library_syncer.supersede_metadata_bundle_if_needed") as mock_super:
        res = client.post(
            "/batch-index",
            json={"keys": ["ATT_A", "ATT_B", "ATT_STANDALONE"]},
        )

    assert res.status_code == 200
    events = parse_sse_events(res.text)
    item_successes = [event["data"] for event in events if event["event"] == "item_success"]
    batch_complete = next(
        event["data"] for event in events if event["event"] == "batch_complete"
    )
    assert [item["key"] for item in item_successes] == [
        "ATT_A",
        "ATT_B",
        "ATT_STANDALONE",
    ]
    assert batch_complete["total"] == 3
    assert batch_complete["processed"] == 3
    assert batch_complete["failed"] == 0
    assert mock_super.call_args_list == [
        call("PARENT_A", syncer),
        call("PARENT_B", syncer),
    ]
