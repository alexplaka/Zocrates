"""
Unit tests for live parent re-resolution in the frontmatter refresher.

An attachment converted while still standalone records a NULL parent in
``conversion_meta``, its bundle frontmatter, and the indexed chunk metadata;
Zotero links the parent item moments later, after which active-scope retrieval
(which joins on ``parent_item_key``) returns nothing for that bundle. These
tests lock in the three-state parent map contract
(``ZoteroDB.get_attachment_parent_map``), the sweep's narrow parent-drift
dispatch, and the three-store persistence of a repaired parent linkage.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zocrates.config import get_fts_db_path
from zocrates.rag import frontmatter_refresher
from zocrates.rag.bundle_catalog import _FRONTMATTER_RE, build_frontmatter
from zocrates.rag.document_processor import _open_meta_db
from zocrates.rag.frontmatter_refresher import (
    _SYNC_STATE_COLLECTIONS_KEY,
    refresh_bundle_frontmatter,
    sync_stale_metadata,
)
from zocrates.rag.toc_generator import generate_toc, save_toc_files
from zocrates.rag.vector_store import _open_fts_db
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
CREATE TABLE deletedCollections (collectionID INTEGER PRIMARY KEY, dateDeleted TIMESTAMP);
CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, contentType TEXT, path TEXT);
CREATE TABLE itemNotes (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, note TEXT, title TEXT);
"""


def _init_mock_zotero_db(sqlite_path: Path, with_item_attachments: bool = True) -> None:
    """Initialize a mock Zotero SQLite database with standard tables and fields."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.executescript(_ZOTERO_SCHEMA)
        if not with_item_attachments:
            conn.execute("DROP TABLE itemAttachments")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (1, 'journalArticle')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (2, 'attachment')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (1, 'title')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (2, 'date')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (3, 'abstractNote')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (4, 'DOI')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (5, 'url')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (6, 'publicationTitle')")
        conn.commit()


def _add_zotero_article(
    sqlite_path: Path,
    item_id: int,
    item_key: str,
    title: str,
    creators: list[tuple[str, str]],
    year: str = "2024",
    collection_ids: list[int] | None = None,
    client_date_modified: str = "2026-08-20 12:00:00",
    item_type_id: int = 1,
) -> None:
    """Insert a journal article record in the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key, clientDateModified, dateModified) "
            "VALUES (?, ?, ?, ?, ?)",
            (item_id, item_type_id, item_key, client_date_modified, client_date_modified),
        )
        title_val = item_id * 10 + 1
        conn.execute("INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)", (title_val, title))
        conn.execute("INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 1, ?)", (item_id, title_val))
        year_val = item_id * 10 + 2
        conn.execute("INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)", (year_val, year))
        conn.execute("INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 2, ?)", (item_id, year_val))
        conn.execute("DELETE FROM itemCreators WHERE itemID = ?", (item_id,))
        for idx, (first, last) in enumerate(creators):
            c_id = item_id * 100 + idx
            conn.execute(
                "INSERT OR REPLACE INTO creators (creatorID, firstName, lastName) VALUES (?, ?, ?)",
                (c_id, first, last),
            )
            conn.execute(
                "INSERT OR REPLACE INTO itemCreators (itemID, creatorID, orderIndex) VALUES (?, ?, ?)",
                (item_id, c_id, idx),
            )
        for coll_id in collection_ids or []:
            conn.execute(
                "INSERT OR REPLACE INTO collectionItems (collectionID, itemID) VALUES (?, ?)",
                (coll_id, item_id),
            )
        conn.commit()


def _add_attachment(
    sqlite_path: Path,
    item_id: int,
    item_key: str,
    parent_item_id: int | None,
    client_date_modified: str = "2026-08-20 12:00:00",
) -> None:
    """Insert an attachment item and its ``itemAttachments`` row."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key, clientDateModified, dateModified) "
            "VALUES (?, 2, ?, ?, ?)",
            (item_id, item_key, client_date_modified, client_date_modified),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemAttachments (itemID, parentItemID, contentType, path) "
            "VALUES (?, ?, 'application/pdf', ?)",
            (item_id, parent_item_id, f"storage/{item_key}/doc.pdf"),
        )
        conn.commit()


def _add_collection(sqlite_path: Path, collection_id: int, key: str, name: str) -> None:
    """Insert a collection row into the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO collections (collectionID, collectionName, key) VALUES (?, ?, ?)",
            (collection_id, name, key),
        )
        conn.commit()


def _trash_item(sqlite_path: Path, item_id: int) -> None:
    """Trash an item the way Zotero does: write a ``deletedItems`` tombstone."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO deletedItems (itemID) VALUES (?)", (item_id,))
        conn.commit()


def _seed_collection_snapshot(cache_dir: Path, catalog: dict[str, str]) -> None:
    """Persist the collection-catalog snapshot so the sweep starts narrow."""
    with _open_meta_db(cache_dir) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
            (_SYNC_STATE_COLLECTIONS_KEY, json.dumps(catalog, sort_keys=True)),
        )
        conn.commit()


def _setup_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create an isolated Zotero profile + corpus cache and return its paths."""
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir(parents=True)
    sqlite_path = zotero_dir / "zotero.sqlite"
    (zotero_dir / "storage").mkdir()
    _init_mock_zotero_db(sqlite_path)
    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    return zotero_dir, sqlite_path, cache_dir


def _create_bundle(
    zotero_dir: Path,
    item_key: str,
    *,
    converted_at: str,
    meta_parent_key: str | None,
    meta_parent_type: str | None,
    fm_parent_key: str | None,
    fm_parent_type: str | None,
    fm_title: str,
    fm_authors: list[str] | None = None,
    fm_year: str | None = None,
    fm_collections: list[dict[str, str]] | None = None,
    chunk_parent: str | None = None,
) -> Path:
    """Create a bundle (document.md, toc.json, conversion_meta row, chunk 0 + 1)

    The frontmatter is produced by ``build_frontmatter`` with the exact arguments
    the refresher passes, so tests can construct bundles whose frontmatter is
    already current and isolate the linkage-specific drift signals.
    """
    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    bundle_dir = cache_dir / item_key
    bundle_dir.mkdir(parents=True, exist_ok=True)

    fm = build_frontmatter(
        item_key=item_key,
        parent_item_type=fm_parent_type,
        title=fm_title,
        collections=fm_collections or [],
        source_path=f"storage/{item_key}/doc.pdf",
        source_hash=f"mock_hash_{item_key}",
        content_type="application/pdf",
        converter_id="markitdown",
        converter_version="1.0",
        converted_at=converted_at,
        parent_item_key=fm_parent_key,
        authors=fm_authors,
        year=fm_year,
        bundle_dir=bundle_dir,
    )
    doc_content = fm + "## Section\n\nBody content\n"
    doc_path = bundle_dir / "document.md"
    doc_path.write_text(doc_content, encoding="utf-8")

    toc_json, toc_md = generate_toc(
        document_md=doc_content,
        title=fm_title,
        abstract=None,
        abstract_source="extractive",
        item_key=item_key,
        parent_item_key=fm_parent_key,
    )
    save_toc_files(bundle_dir, toc_json, toc_md)

    with _open_meta_db(cache_dir) as meta_conn:
        meta_conn.execute(
            "INSERT OR REPLACE INTO conversion_meta (item_key, converter_id, converter_version, source_path, "
            "content_type, parent_item_type, converted_at, source_hash, char_count, parent_item_key, title) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_key,
                "markitdown",
                "1.0",
                f"storage/{item_key}/doc.pdf",
                "application/pdf",
                meta_parent_type,
                converted_at,
                f"mock_hash_{item_key}",
                len(doc_content),
                meta_parent_key,
                fm_title,
            ),
        )
        meta_conn.commit()

    fm_lines = len(fm.rstrip("\r\n").splitlines())
    fts_path = get_fts_db_path(zotero_dir)
    with _open_fts_db(fts_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chunk_meta "
            "(chunk_id, item_key, item_id, chunk_index, chunk_type, parent_item_key, line_start, line_end) "
            "VALUES (?, ?, ?, 0, 'frontmatter', ?, 1, ?)",
            (f"{item_key}::0", item_key, 1, chunk_parent, fm_lines),
        )
        conn.execute(
            "INSERT OR REPLACE INTO chunk_meta "
            "(chunk_id, item_key, item_id, chunk_index, chunk_type, parent_item_key, line_start, line_end) "
            "VALUES (?, ?, ?, 1, 'text', ?, ?, ?)",
            (f"{item_key}::1", item_key, 1, chunk_parent, fm_lines + 1, fm_lines + 3),
        )
        conn.execute(
            "INSERT OR REPLACE INTO chunks_fts (chunk_id, item_key, chunk_text) VALUES (?, ?, ?)",
            (f"{item_key}::0", item_key, fm),
        )
        conn.commit()

    return doc_path


def _make_stub_store(fts_path: Path) -> MagicMock:
    """Return a VectorStore stub whose ``fts_path`` points at the test FTS DB."""
    store = MagicMock()
    store.fts_path = fts_path
    return store


def _parent_values(sqlite_path: Path, parent_key: str) -> dict:
    """Return the live parent's frontmatter-shaping fields via ZoteroDB."""
    item = ZoteroDB(sqlite_path, sqlite_path.parent / "storage").get_item_by_key(parent_key)
    assert item is not None
    return {
        "type": item.item_type,
        "title": item.title,
        "authors": item.creators,
        "year": item.year,
        "collections": [
            {"name": c.name, "collection_key": c.key} for c in item.collections
        ],
    }


def _chunk_parents(fts_path: Path, item_key: str) -> list[str | None]:
    """Return the stored ``parent_item_key`` for every chunk of an item."""
    with _open_fts_db(fts_path) as conn:
        rows = conn.execute(
            "SELECT parent_item_key FROM chunk_meta WHERE item_key = ? ORDER BY chunk_index",
            (item_key,),
        ).fetchall()
    return [row["parent_item_key"] for row in rows]


# ---------------------------------------------------------------------------
# 1. ZoteroDB.get_attachment_parent_map Three-State Contract
# ---------------------------------------------------------------------------


def test_get_attachment_parent_map_three_state_contract(tmp_path: Path):
    """Parented, standalone, trashed attachment, and trashed parent are distinguished."""
    sqlite_path = tmp_path / "zotero.sqlite"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    _init_mock_zotero_db(sqlite_path)

    _add_zotero_article(sqlite_path, 1, "PARENT_LIVE", "Live Parent", [("Alice", "Smith")])
    _add_zotero_article(sqlite_path, 2, "PARENT_GONE", "Trashed Parent", [("Bob", "Jones")])
    _add_attachment(sqlite_path, 10, "ATT_PARENTED", parent_item_id=1)
    _add_attachment(sqlite_path, 11, "ATT_STANDALONE", parent_item_id=None)
    _add_attachment(sqlite_path, 12, "ATT_TRASHED", parent_item_id=1)
    _add_attachment(sqlite_path, 13, "ATT_TRASHED_PARENT", parent_item_id=2)
    _add_attachment(sqlite_path, 14, "ATT_DANGLING", parent_item_id=999)

    _trash_item(sqlite_path, 2)
    _trash_item(sqlite_path, 12)

    db = ZoteroDB(sqlite_path, storage_dir)
    assert db.get_attachment_parent_map() == {
        "ATT_PARENTED": ("PARENT_LIVE", "journalArticle"),
        "ATT_STANDALONE": (None, None),
    }


def test_get_attachment_parent_map_missing_table_returns_empty(tmp_path: Path):
    """A schema without ``itemAttachments`` yields an empty map (unknown for all keys)."""
    sqlite_path = tmp_path / "zotero.sqlite"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    _init_mock_zotero_db(sqlite_path, with_item_attachments=False)

    db = ZoteroDB(sqlite_path, storage_dir)
    assert db.get_attachment_parent_map() == {}


# ---------------------------------------------------------------------------
# 2. Sweep Repair of a NULL-Parent Bundle
# ---------------------------------------------------------------------------


def test_sweep_repairs_null_parent_bundle(tmp_path: Path):
    """A bundle converted while standalone is re-linked to its live parent."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_collection(sqlite_path, collection_id=1, key="COL_REPAIRED", name="Repaired Collection")
    _add_zotero_article(
        sqlite_path,
        item_id=1,
        item_key="PARENT1",
        title="Live Parent Paper",
        creators=[("Alice", "Smith")],
        year="2024",
        collection_ids=[1],
        client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type="attachment",
        fm_title="PDF",
        chunk_parent=None,
    )
    _seed_collection_snapshot(cache_dir, {"COL_REPAIRED": "Repaired Collection"})
    store = _make_stub_store(get_fts_db_path(zotero_dir))

    # dry_run previews the repair without touching any store.
    res_dry = sync_stale_metadata(zotero_dir=zotero_dir, store=store, dry_run=True)
    assert res_dry == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    store.update_metadata.assert_not_called()
    assert "parent_item_key: null" in doc_path.read_text(encoding="utf-8")

    res = sync_stale_metadata(zotero_dir=zotero_dir, store=store)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "parent_item_key: PARENT1" in content
    assert "type: journalArticle" in content
    assert "title: Live Parent Paper" in content
    assert "Repaired Collection" in content
    assert "COL_REPAIRED" in content

    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type, title FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"
    assert row["title"] == "Live Parent Paper"

    fts_path = get_fts_db_path(zotero_dir)
    assert _chunk_parents(fts_path, "ATT1") == ["PARENT1", "PARENT1"]

    store.update_metadata.assert_called_once_with(
        "ATT1", {"document_title": "Live Parent Paper", "parent_item_key": "PARENT1"}
    )

    # A second sweep after the repair is a no-op.
    res_second = sync_stale_metadata(zotero_dir=zotero_dir, store=store)
    assert res_second == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}


def test_sweep_follows_reparented_attachment(tmp_path: Path):
    """A live parent that differs from the stored parent wins and overwrites every store."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT_OLD", title="Old Parent Title",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_zotero_article(
        sqlite_path, item_id=2, item_key="PARENT_NEW", title="New Parent Title",
        creators=[("Bob", "Jones")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=2,
        client_date_modified=mod_fresh,
    )
    old_values = _parent_values(sqlite_path, "PARENT_OLD")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT_OLD",
        meta_parent_type=old_values["type"],
        fm_parent_key="PARENT_OLD",
        fm_parent_type=old_values["type"],
        fm_title=old_values["title"],
        fm_authors=old_values["authors"],
        fm_year=old_values["year"],
        chunk_parent="PARENT_OLD",
    )

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "parent_item_key: PARENT_NEW" in content
    assert "New Parent Title" in content
    assert "Old Parent Title" not in content

    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type, title FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT_NEW"
    assert row["parent_item_type"] == "journalArticle"
    assert row["title"] == "New Parent Title"

    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["PARENT_NEW", "PARENT_NEW"]


# ---------------------------------------------------------------------------
# 3. Untouched States: Standalone, Trashed Parent, Fail-Open Parent Map
# ---------------------------------------------------------------------------


def test_sweep_leaves_standalone_with_stored_parent_untouched(tmp_path: Path):
    """A live standalone attachment never clears a stored parent nor rewrites the bundle."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Stored Parent Title",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=None,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )
    mtime_before = doc_path.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert "parent_item_key: PARENT1" in doc_path.read_text(encoding="utf-8")

    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"


def test_sweep_leaves_trashed_parent_bundle_untouched(tmp_path: Path):
    """A trashed parent (omitted from the parent map) never dispatches its attachment."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Trashed Parent Title",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )
    _trash_item(sqlite_path, 1)
    mtime_before = doc_path.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert "Trashed Parent Title" in doc_path.read_text(encoding="utf-8")


def test_parent_map_failure_is_fail_open(tmp_path: Path, monkeypatch):
    """A raising parent map disables drift dispatch but the sweep still runs stored values."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Fail Open Title",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )
    doc_before = doc_path.read_text(encoding="utf-8")

    def _boom(self):
        raise RuntimeError("zotero.sqlite locked")

    monkeypatch.setattr(ZoteroDB, "get_attachment_parent_map", _boom)

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.read_text(encoding="utf-8") == doc_before
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"


# ---------------------------------------------------------------------------
# 4. chunk_meta-Only Drift and ''/NULL Normalization
# ---------------------------------------------------------------------------


def test_chunk_meta_only_drift_dispatched_and_repaired(tmp_path: Path):
    """Stale chunk_meta linkage alone (conversion_meta/frontmatter current) is repaired."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Chunk Drift Paper",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent=None,
    )
    doc_before = doc_path.read_text(encoding="utf-8")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    # Frontmatter was already current: the repair touched only the linkage stores.
    assert doc_path.read_text(encoding="utf-8") == doc_before
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["PARENT1", "PARENT1"]
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"

    res_second = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_second == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}


def test_empty_string_and_null_parent_normalization_no_oscillation(tmp_path: Path):
    """Stored ``''`` versus NULL and a live parent never oscillate across sweeps."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Normalized Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    # Standalone attachment with an empty-string stored parent in conversion_meta.
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT_STANDALONE", parent_item_id=None,
        client_date_modified=mod_fresh,
    )
    standalone_doc = _create_bundle(
        zotero_dir,
        "ATT_STANDALONE",
        converted_at=conv_time,
        meta_parent_key="",
        meta_parent_type="attachment",
        fm_parent_key=None,
        fm_parent_type="attachment",
        fm_title="Standalone PDF",
        chunk_parent=None,
    )
    # Live-parented attachment whose stored conversion_meta parent is NULL.
    _add_attachment(
        sqlite_path, item_id=11, item_key="ATT_REPAIR", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    repair_doc = _create_bundle(
        zotero_dir,
        "ATT_REPAIR",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type="attachment",
        fm_title="PDF",
        chunk_parent=None,
    )
    standalone_mtime_before = standalone_doc.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    assert standalone_doc.stat().st_mtime_ns == standalone_mtime_before
    with _open_meta_db(cache_dir) as meta_conn:
        standalone_row = meta_conn.execute(
            "SELECT parent_item_key FROM conversion_meta WHERE item_key = 'ATT_STANDALONE'"
        ).fetchone()
    assert standalone_row["parent_item_key"] == ""
    assert "parent_item_key: PARENT1" in repair_doc.read_text(encoding="utf-8")

    # Direct refresh of the ''-stored standalone bundle is a no-op (no oscillation).
    parent_map = ZoteroDB(sqlite_path, zotero_dir / "storage").get_attachment_parent_map()
    direct = refresh_bundle_frontmatter(
        zotero_dir=zotero_dir,
        target_keys=["ATT_STANDALONE"],
        parent_map=parent_map,
    )
    assert direct == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}

    # Next sweep is quiet: the repaired bundle converged, the standalone never moved.
    res_second = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_second == {"total": 2, "updated": 0, "skipped": 2, "errored": 0}


# ---------------------------------------------------------------------------
# 5. Three-State Fail-Open Hardenings and Store-Parity Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dispatch", ["timestamp", "full_pass"])
def test_standalone_null_parent_type_stays_null_when_dispatched(
    tmp_path: Path, dispatch: str
):
    """A standalone bundle with a NULL stored parent type never gains 'attachment'."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    att_modified = (
        now.strftime("%Y-%m-%d %H:%M:%S")
        if dispatch == "timestamp"
        else (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    )

    _add_attachment(
        sqlite_path,
        item_id=10,
        item_key="ATT_STANDALONE",
        parent_item_id=None,
        client_date_modified=att_modified,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT_STANDALONE",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type=None,
        fm_title="Standalone PDF",
        chunk_parent=None,
    )
    if dispatch == "full_pass":
        # A non-empty collection catalog with no snapshot forces a full pass.
        _add_collection(sqlite_path, collection_id=99, key="COL_TRIGGER", name="Trigger")
    doc_before = doc_path.read_text(encoding="utf-8")
    mtime_before = doc_path.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert doc_path.read_text(encoding="utf-8") == doc_before
    assert "type: document" in doc_before
    assert "type: attachment" not in doc_before

    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT_STANDALONE'"
        ).fetchone()
    assert row["parent_item_key"] is None
    assert row["parent_item_type"] is None

    res_second = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_second == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}


def test_trashed_parent_with_chunk_mismatch_not_dispatched(tmp_path: Path):
    """A trashed-parent bundle is never dispatched, even with a chunk_meta mismatch."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT_LIVE", title="Live Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_zotero_article(
        sqlite_path, item_id=2, item_key="PARENT_TRASHED", title="Trashed Parent",
        creators=[("Bob", "Jones")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT_LIVE", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=11, item_key="ATT_TRASHED", parent_item_id=2,
        client_date_modified=mod_fresh,
    )

    live_values = _parent_values(sqlite_path, "PARENT_LIVE")
    live_doc = _create_bundle(
        zotero_dir,
        "ATT_LIVE",
        converted_at=conv_time,
        meta_parent_key="PARENT_LIVE",
        meta_parent_type=live_values["type"],
        fm_parent_key="PARENT_LIVE",
        fm_parent_type=live_values["type"],
        fm_title=live_values["title"],
        fm_authors=live_values["authors"],
        fm_year=live_values["year"],
        chunk_parent="PARENT_LIVE",
    )
    trashed_values = _parent_values(sqlite_path, "PARENT_TRASHED")
    trashed_doc = _create_bundle(
        zotero_dir,
        "ATT_TRASHED",
        converted_at=conv_time,
        meta_parent_key="PARENT_TRASHED",
        meta_parent_type=trashed_values["type"],
        fm_parent_key="PARENT_TRASHED",
        fm_parent_type=trashed_values["type"],
        fm_title=trashed_values["title"],
        fm_authors=trashed_values["authors"],
        fm_year=trashed_values["year"],
        chunk_parent=None,
    )
    _trash_item(sqlite_path, 2)
    live_mtime = live_doc.stat().st_mtime_ns
    trashed_mtime = trashed_doc.stat().st_mtime_ns
    trashed_before = trashed_doc.read_text(encoding="utf-8")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 2, "updated": 0, "skipped": 2, "errored": 0}
    assert live_doc.stat().st_mtime_ns == live_mtime
    assert trashed_doc.stat().st_mtime_ns == trashed_mtime
    assert trashed_doc.read_text(encoding="utf-8") == trashed_before
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT_TRASHED") == [None, None]
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT_TRASHED'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT_TRASHED"
    assert row["parent_item_type"] == "journalArticle"


def test_parent_map_failure_with_stored_chunk_mismatch_not_dispatched(
    tmp_path: Path, monkeypatch
):
    """A failed parent-map read never dispatches chunk drift or clears a correct chunk."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Live Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    # conversion_meta/frontmatter hold the stale standalone state; chunk_meta is correct.
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type=None,
        fm_title="Standalone PDF",
        chunk_parent="PARENT1",
    )
    doc_before = doc_path.read_text(encoding="utf-8")
    mtime_before = doc_path.stat().st_mtime_ns

    def _boom(self):
        raise RuntimeError("zotero.sqlite locked")

    monkeypatch.setattr(ZoteroDB, "get_attachment_parent_map", _boom)

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert doc_path.read_text(encoding="utf-8") == doc_before
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["PARENT1", "PARENT1"]
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] is None
    assert row["parent_item_type"] is None


def test_parent_type_only_drift_dispatched_and_repaired(tmp_path: Path):
    """Same parent key but a stale stored parent type dispatches and is repaired."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Typed Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type="book",
        fm_parent_key="PARENT1",
        fm_parent_type="book",
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "type: journalArticle" in content
    assert "type: book" not in content
    assert "parent_item_key: PARENT1" in content
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["PARENT1", "PARENT1"]

    res_second = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_second == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}


def test_reparented_to_different_item_type_updates_type(tmp_path: Path):
    """Reparenting onto a different item type updates frontmatter and conversion_meta."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (3, 'book')")
        conn.commit()
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT_OLD", title="Old Article",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_zotero_article(
        sqlite_path, item_id=2, item_key="PARENT_BOOK", title="New Book",
        creators=[("Bob", "Jones")], client_date_modified=mod_fresh,
        item_type_id=3,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=2,
        client_date_modified=mod_fresh,
    )
    old_values = _parent_values(sqlite_path, "PARENT_OLD")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT_OLD",
        meta_parent_type=old_values["type"],
        fm_parent_key="PARENT_OLD",
        fm_parent_type=old_values["type"],
        fm_title=old_values["title"],
        fm_authors=old_values["authors"],
        fm_year=old_values["year"],
        chunk_parent="PARENT_OLD",
    )

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "parent_item_key: PARENT_BOOK" in content
    assert "type: book" in content
    assert "title: New Book" in content
    assert "parent_item_key: PARENT_OLD" not in content
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type, title FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT_BOOK"
    assert row["parent_item_type"] == "book"
    assert row["title"] == "New Book"
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == [
        "PARENT_BOOK",
        "PARENT_BOOK",
    ]


@pytest.mark.parametrize("parent_state", ["trashed", "missing"])
def test_direct_refresh_with_trashed_or_missing_parent_keeps_stored_type(
    tmp_path: Path, parent_state: str
):
    """Direct refresh on a trashed/missing parent never overwrites the stored item type."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Orphaned Paper",
        creators=[], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type="journalArticle",
        fm_parent_key="PARENT1",
        fm_parent_type="journalArticle",
        fm_title="Orphaned Paper",
        chunk_parent="PARENT1",
    )
    if parent_state == "trashed":
        _trash_item(sqlite_path, 1)
    else:
        with sqlite3.connect(str(sqlite_path)) as conn:
            conn.execute("DELETE FROM items WHERE itemID = 1")
            conn.commit()
    doc_before = doc_path.read_text(encoding="utf-8")
    mtime_before = doc_path.stat().st_mtime_ns
    parent_map = ZoteroDB(sqlite_path, zotero_dir / "storage").get_attachment_parent_map()

    res = refresh_bundle_frontmatter(
        zotero_dir=zotero_dir,
        target_keys=["ATT1"],
        parent_map=parent_map,
    )
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert doc_path.read_text(encoding="utf-8") == doc_before
    assert "type: journalArticle" in doc_before
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"


def test_dry_run_chunk_and_type_drift_counts_without_writes(tmp_path: Path):
    """dry_run counts chunk-only and type-only drift without touching any store."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Parent Paper",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT_CHUNK", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=11, item_key="ATT_TYPE", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    chunk_doc = _create_bundle(
        zotero_dir,
        "ATT_CHUNK",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent=None,
    )
    type_doc = _create_bundle(
        zotero_dir,
        "ATT_TYPE",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type="book",
        fm_parent_key="PARENT1",
        fm_parent_type="book",
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )
    chunk_before = chunk_doc.read_text(encoding="utf-8")
    type_before = type_doc.read_text(encoding="utf-8")
    chunk_mtime = chunk_doc.stat().st_mtime_ns
    type_mtime = type_doc.stat().st_mtime_ns
    store = _make_stub_store(get_fts_db_path(zotero_dir))

    res = sync_stale_metadata(zotero_dir=zotero_dir, store=store, dry_run=True)
    assert res == {"total": 2, "updated": 2, "skipped": 0, "errored": 0}
    assert chunk_doc.stat().st_mtime_ns == chunk_mtime
    assert type_doc.stat().st_mtime_ns == type_mtime
    assert chunk_doc.read_text(encoding="utf-8") == chunk_before
    assert type_doc.read_text(encoding="utf-8") == type_before
    fts_path = get_fts_db_path(zotero_dir)
    assert _chunk_parents(fts_path, "ATT_CHUNK") == [None, None]
    assert _chunk_parents(fts_path, "ATT_TYPE") == ["PARENT1", "PARENT1"]
    with _open_meta_db(cache_dir) as meta_conn:
        rows = meta_conn.execute(
            "SELECT item_key, parent_item_type, updated_at FROM conversion_meta ORDER BY item_key"
        ).fetchall()
    assert [(r["item_key"], r["parent_item_type"], r["updated_at"]) for r in rows] == [
        ("ATT_CHUNK", "journalArticle", None),
        ("ATT_TYPE", "book", None),
    ]
    store.update_metadata.assert_not_called()
    store.update_chunk_text_preserve_vector.assert_not_called()


@pytest.mark.parametrize("fts_state", ["missing", "corrupt"])
def test_missing_or_unreadable_fts_still_repairs_live_parent_drift(
    tmp_path: Path, fts_state: str
):
    """Live parent drift is repaired in frontmatter/conversion_meta without a usable FTS db."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Recovered Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type="attachment",
        fm_title="PDF",
        chunk_parent=None,
    )
    fts_path = get_fts_db_path(zotero_dir)
    for variant in fts_path.parent.glob(fts_path.name + "*"):
        variant.unlink()
    if fts_state == "corrupt":
        fts_path.write_bytes(b"not a sqlite database")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "parent_item_key: PARENT1" in content
    assert "type: journalArticle" in content
    assert "title: Recovered Parent" in content
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"


def test_missing_chunk0_row_no_crash_no_spurious_dispatch(tmp_path: Path):
    """A bundle without a chunk-0 chunk_meta row neither crashes nor dispatches spuriously."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Chunkless Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    values = _parent_values(sqlite_path, "PARENT1")
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type=values["type"],
        fm_parent_key="PARENT1",
        fm_parent_type=values["type"],
        fm_title=values["title"],
        fm_authors=values["authors"],
        fm_year=values["year"],
        chunk_parent="PARENT1",
    )
    fts_path = get_fts_db_path(zotero_dir)
    with _open_fts_db(fts_path) as conn:
        conn.execute(
            "DELETE FROM chunk_meta WHERE item_key = 'ATT1' AND chunk_index = 0"
        )
        conn.commit()
    doc_before = doc_path.read_text(encoding="utf-8")
    mtime_before = doc_path.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}
    assert doc_path.stat().st_mtime_ns == mtime_before
    assert doc_path.read_text(encoding="utf-8") == doc_before
    assert _chunk_parents(fts_path, "ATT1") == ["PARENT1"]


def test_parent_repair_shifts_body_chunks_and_toc(tmp_path: Path):
    """A frontmatter ΔL from parent repair shifts body chunk offsets and toc s0.end_line."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_collection(sqlite_path, collection_id=1, key="COL_SHIFT", name="Shifted Collection")
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Line Shift Parent",
        creators=[("Alice", "Smith")], year="2025", collection_ids=[1],
        client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type=None,
        fm_title="PDF",
        chunk_parent=None,
    )
    bundle_dir = doc_path.parent
    fts_path = get_fts_db_path(zotero_dir)
    old_toc = json.loads((bundle_dir / "toc.json").read_text(encoding="utf-8"))
    old_fm_lines = old_toc["sections"][0]["end_line"]
    with _open_fts_db(fts_path) as conn:
        old_body = conn.execute(
            "SELECT line_start, line_end FROM chunk_meta WHERE chunk_id = 'ATT1::1'"
        ).fetchone()

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    new_content = doc_path.read_text(encoding="utf-8")
    fm_match = _FRONTMATTER_RE.match(new_content)
    assert fm_match is not None
    new_fm_lines = len(fm_match.group(0).rstrip("\r\n").splitlines())
    delta = new_fm_lines - old_fm_lines
    assert delta > 0

    new_toc = json.loads((bundle_dir / "toc.json").read_text(encoding="utf-8"))
    assert new_toc["sections"][0]["end_line"] == new_fm_lines
    with _open_fts_db(fts_path) as conn:
        c0 = conn.execute(
            "SELECT line_end FROM chunk_meta WHERE chunk_id = 'ATT1::0'"
        ).fetchone()
        c1 = conn.execute(
            "SELECT line_start, line_end FROM chunk_meta WHERE chunk_id = 'ATT1::1'"
        ).fetchone()
    assert c0["line_end"] == new_fm_lines
    assert c1["line_start"] == old_body["line_start"] + delta
    assert c1["line_end"] == old_body["line_end"] + delta


@pytest.mark.parametrize(
    ("table_to_drop", "expected"),
    [
        ("deletedItems", {"ATT": ("PARENT", "journalArticle")}),
        ("itemTypes", {"ATT": ("PARENT", None)}),
    ],
)
def test_get_attachment_parent_map_without_deleted_items_or_item_types(
    tmp_path: Path, table_to_drop: str, expected: dict
):
    """Optional schema tables missing from zotero.sqlite do not break the parent map."""
    sqlite_path = tmp_path / "zotero.sqlite"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    _init_mock_zotero_db(sqlite_path)
    _add_zotero_article(sqlite_path, 1, "PARENT", "Parent Paper", [("Alice", "Smith")])
    _add_attachment(sqlite_path, 10, "ATT", parent_item_id=1)
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(f"DROP TABLE {table_to_drop}")
        conn.commit()

    db = ZoteroDB(sqlite_path, storage_dir)
    assert db.get_attachment_parent_map() == expected


def test_full_pass_repairs_parent_drift_without_drift_scan(tmp_path: Path, monkeypatch):
    """A full pass repairs parent drift through the writer without scanning drift keys."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_collection(sqlite_path, collection_id=1, key="COL_FULL", name="Full Collection")
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Full Pass Parent",
        creators=[("Alice", "Smith")], collection_ids=[1],
        client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type=None,
        fm_title="PDF",
        chunk_parent=None,
    )

    def _fail(*args, **kwargs):
        raise AssertionError("_parent_drift_keys must not run on a full pass")

    monkeypatch.setattr(frontmatter_refresher, "_parent_drift_keys", _fail)

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "parent_item_key: PARENT1" in content
    assert "type: journalArticle" in content
    assert "title: Full Pass Parent" in content
    assert "COL_FULL" in content
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "journalArticle"
    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["PARENT1", "PARENT1"]


# ---------------------------------------------------------------------------
# 6. Failed Parent-Map Read and Legacy/Direct Callers Suppress Linkage Writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dispatch", ["timestamp", "full_pass"])
def test_parent_map_failure_with_dispatched_bundle_preserves_chunk_parent(
    tmp_path: Path, monkeypatch, dispatch: str
):
    """A dispatched bundle whose parent map read failed never writes parent linkage."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    att_modified = (
        now.strftime("%Y-%m-%d %H:%M:%S")
        if dispatch == "timestamp"
        else (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    )

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Live Parent",
        creators=[("Alice", "Smith")], client_date_modified=att_modified,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=att_modified,
    )
    # Attachment fallback carries a fresh title so the writer rewrites frontmatter.
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (101, ?)",
            ("Attachment PDF Title",),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (10, 1, 101)"
        )
        conn.commit()
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key=None,
        meta_parent_type=None,
        fm_parent_key=None,
        fm_parent_type=None,
        fm_title="Standalone PDF",
        chunk_parent="P1",
    )
    if dispatch == "full_pass":
        _add_collection(sqlite_path, collection_id=99, key="COL_TRIGGER", name="Trigger")

    def _boom(self):
        raise RuntimeError("zotero.sqlite locked")

    monkeypatch.setattr(ZoteroDB, "get_attachment_parent_map", _boom)
    store = _make_stub_store(get_fts_db_path(zotero_dir))

    res = sync_stale_metadata(zotero_dir=zotero_dir, store=store)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    assert "Attachment PDF Title" in doc_path.read_text(encoding="utf-8")

    fts_path = get_fts_db_path(zotero_dir)
    assert _chunk_parents(fts_path, "ATT1") == ["P1", "P1"]
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type, title FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] is None
    assert row["parent_item_type"] is None
    assert row["title"] == "Attachment PDF Title"

    store.update_metadata.assert_called_once()
    meta_payload = store.update_metadata.call_args.args[1]
    assert meta_payload == {"document_title": "Attachment PDF Title"}
    assert "parent_item_key" not in meta_payload


def test_direct_refresh_without_parent_map_writes_no_parent_linkage(tmp_path: Path):
    """Legacy/direct callers (parent_map=None) rewrite frontmatter but never parent linkage."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1", title="Renamed Parent",
        creators=[("Alice", "Smith")], client_date_modified=mod_fresh,
    )
    _add_attachment(
        sqlite_path, item_id=10, item_key="ATT1", parent_item_id=1,
        client_date_modified=mod_fresh,
    )
    doc_path = _create_bundle(
        zotero_dir,
        "ATT1",
        converted_at=conv_time,
        meta_parent_key="PARENT1",
        meta_parent_type="book",
        fm_parent_key="PARENT1",
        fm_parent_type="book",
        fm_title="Old Parent Title",
        chunk_parent="P0",
    )
    store = _make_stub_store(get_fts_db_path(zotero_dir))

    res = refresh_bundle_frontmatter(
        zotero_dir=zotero_dir,
        target_keys=["ATT1"],
        store=store,
        parent_map=None,
    )
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "title: Renamed Parent" in content
    assert "type: journalArticle" in content

    assert _chunk_parents(get_fts_db_path(zotero_dir), "ATT1") == ["P0", "P0"]
    with _open_meta_db(cache_dir) as meta_conn:
        row = meta_conn.execute(
            "SELECT parent_item_key, parent_item_type, title FROM conversion_meta WHERE item_key = 'ATT1'"
        ).fetchone()
    assert row["parent_item_key"] == "PARENT1"
    assert row["parent_item_type"] == "book"
    assert row["title"] == "Renamed Parent"

    store.update_metadata.assert_called_once()
    meta_payload = store.update_metadata.call_args.args[1]
    assert meta_payload == {"document_title": "Renamed Parent"}
    assert "parent_item_key" not in meta_payload
