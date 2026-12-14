"""
Unit tests for collection-catalog snapshot syncing in the frontmatter refresher.

Zotero records collection renames only on the ``collections`` row, so item
timestamps are blind to them. These tests lock in the persisted
``{collection_key: name}`` snapshot (``sync_state`` in ``conversion_meta.db``):
renames/additions narrow the dispatch to affected members, deletions fall back
to a full pass, and a missing snapshot self-heals pre-existing drift once.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from zocrates.rag.document_processor import _open_meta_db
from zocrates.rag.frontmatter_refresher import (
    _SYNC_STATE_COLLECTIONS_KEY,
    sync_stale_metadata,
)

# Same mock Zotero schema as test_frontmatter_refresher.py (includes collections,
# collectionItems, and deletedItems).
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


def _init_mock_zotero_db(sqlite_path: Path) -> None:
    """Initialize a mock Zotero SQLite database with standard tables and fields."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.executescript(_ZOTERO_SCHEMA)
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (1, 'journalArticle')")
        conn.execute("INSERT INTO itemTypes (itemTypeID, typeName) VALUES (2, 'attachment')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (1, 'title')")
        conn.execute("INSERT INTO fields (fieldID, fieldName) VALUES (2, 'date')")
        conn.commit()


def _add_zotero_article(
    sqlite_path: Path,
    item_id: int,
    item_key: str,
    title: str,
    creators: list[tuple[str, str]],
    client_date_modified: str = "2026-08-20 12:00:00",
) -> None:
    """Insert a journal article record in the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key, clientDateModified, dateModified) "
            "VALUES (?, 1, ?, ?, ?)",
            (item_id, item_key, client_date_modified, client_date_modified),
        )
        val_id = item_id * 10 + 1
        conn.execute("INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)", (val_id, title))
        conn.execute("INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 1, ?)", (item_id, val_id))
        for idx, (first, last) in enumerate(creators):
            c_id = item_id * 100 + idx
            conn.execute("INSERT OR REPLACE INTO creators (creatorID, firstName, lastName) VALUES (?, ?, ?)", (c_id, first, last))
            conn.execute("INSERT OR REPLACE INTO itemCreators (itemID, creatorID, orderIndex) VALUES (?, ?, ?)", (item_id, c_id, idx))
        conn.commit()


def _add_collection(sqlite_path: Path, collection_id: int, key: str, name: str) -> None:
    """Insert a collection row into the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO collections (collectionID, collectionName, key) VALUES (?, ?, ?)",
            (collection_id, name, key),
        )
        conn.commit()


def _link_item(sqlite_path: Path, collection_id: int, item_id: int) -> None:
    """Link an item to a collection in the mock Zotero database."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO collectionItems (collectionID, itemID) VALUES (?, ?)",
            (collection_id, item_id),
        )
        conn.commit()


def _rename_collection(sqlite_path: Path, collection_id: int, new_name: str) -> None:
    """Rename a collection row without touching any items row (Zotero parity)."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "UPDATE collections SET collectionName = ? WHERE collectionID = ?",
            (new_name, collection_id),
        )
        conn.commit()


def _delete_collection(sqlite_path: Path, collection_id: int) -> None:
    """Trash a collection the way Zotero does: keep the rows, write a tombstone."""
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO deletedCollections (collectionID, dateDeleted) "
            "VALUES (?, '2026-12-04 16:50:35')",
            (collection_id,),
        )
        conn.commit()


def _create_collection_bundle(
    cache_dir: Path,
    item_key: str,
    parent_key: str,
    initial_title: str,
    converted_at: str,
    collection_key: str | None,
    collection_name: str,
) -> Path:
    """Create a mock bundle whose frontmatter records a collection membership.

    Mirrors ``_create_mock_bundle`` in test_library_syncer_metadata_sync.py but
    seeds ``member_of_collections`` so a rename/deletion is observable.
    """
    bundle_dir = cache_dir / item_key
    bundle_dir.mkdir(parents=True, exist_ok=True)
    if collection_key is not None:
        coll_block = (
            f"member_of_collections:\n"
            f"- collection_key: {collection_key}\n"
            f"  name: {collection_name}\n"
        )
    else:
        coll_block = "member_of_collections: []\n"
    doc_content = (
        f"---\n"
        f"type: journalArticle\n"
        f"okf_version: '0.2'\n"
        f"item_key: {item_key}\n"
        f"parent_item_key: {parent_key}\n"
        f"title: {initial_title}\n"
        f"authors:\n"
        f"- Alice Smith\n"
        f"year: 2024\n"
        f"{coll_block}"
        f"source:\n"
        f"  path: ../../../storage/{item_key}/doc.pdf\n"
        f"  hash: mock_hash_{item_key}\n"
        f"  content_type: application/pdf\n"
        f"provenance:\n"
        f"  converter_id: markitdown\n"
        f"  converter_version: '1.0'\n"
        f"  converted_at: '{converted_at}'\n"
        f"---\n\n## Section\n\nBody content\n"
    )
    doc_path = bundle_dir / "document.md"
    doc_path.write_text(doc_content, encoding="utf-8")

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
                "journalArticle",
                converted_at,
                f"mock_hash_{item_key}",
                len(doc_content),
                parent_key,
                initial_title,
            ),
        )
        meta_conn.commit()

    return doc_path


def _create_note_bundle(
    cache_dir: Path,
    item_key: str,
    parent_key: str,
    converted_at: str,
    content_type: str = "text/note",
) -> Path:
    """Create a mock ``text/note`` or ``text/zotero-metadata`` bundle and metadata entry."""
    source_path = (
        f"zotero://note/{item_key}"
        if content_type == "text/note"
        else f"zotero://item/{item_key}"
    )
    template = (
        f"---\n"
        f"type: note\n"
        f"okf_version: '0.2'\n"
        f"item_key: {item_key}\n"
        f"parent_item_key: {parent_key}\n"
        f"title: Research Note\n"
        f"member_of_collections: []\n"
        f"source:\n"
        f"  path: {source_path}\n"
        f"  hash: mock_hash_{item_key}\n"
        f"  content_type: {content_type}\n"
        f"provenance:\n"
        f"  converter_id: note\n"
        f"  converter_version: '1.0'\n"
        f"  converted_at: '{converted_at}'\n"
        f"---\n\nNote body content\n"
    )
    doc_content = template
    bundle_dir = cache_dir / item_key
    bundle_dir.mkdir(parents=True, exist_ok=True)
    doc_path = bundle_dir / "document.md"
    doc_path.write_text(doc_content, encoding="utf-8")

    with _open_meta_db(cache_dir) as meta_conn:
        meta_conn.execute(
            "INSERT OR REPLACE INTO conversion_meta (item_key, converter_id, converter_version, source_path, "
            "content_type, parent_item_type, converted_at, source_hash, char_count, parent_item_key, title) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_key,
                "note",
                "1.0",
                source_path,
                content_type,
                "note",
                converted_at,
                f"mock_hash_{item_key}",
                len(doc_content),
                parent_key,
                "Research Note",
            ),
        )
        meta_conn.commit()

    return doc_path


def _setup_env(tmp_path: Path):
    """Create an isolated Zotero profile + corpus cache and return its paths."""
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir(parents=True)
    sqlite_path = zotero_dir / "zotero.sqlite"
    (zotero_dir / "storage").mkdir()
    _init_mock_zotero_db(sqlite_path)
    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    return zotero_dir, sqlite_path, cache_dir


def _read_sync_state_value(cache_dir: Path) -> str | None:
    """Read the persisted collection-catalog snapshot from conversion_meta.db."""
    with _open_meta_db(cache_dir) as conn:
        row = conn.execute(
            "SELECT value FROM sync_state WHERE key = ?", (_SYNC_STATE_COLLECTIONS_KEY,)
        ).fetchone()
    return row["value"] if row is not None else None


def test_collection_rename_refreshes_only_affected_bundles(tmp_path: Path):
    """A collection rename (items untouched) dispatches only that collection's members."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Rename Target Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Coding Agents!")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Rename Target Title", conv_time,
        collection_key="COL1", collection_name="Coding Agents!",
    )

    # Seed the snapshot: first sweep bootstraps (self-heal pass, name still matches).
    sync_stale_metadata(zotero_dir=zotero_dir)
    assert _read_sync_state_value(cache_dir) is not None

    # Rename the collection without touching items.clientDateModified.
    _rename_collection(sqlite_path, collection_id=1, new_name="Coding Agents")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "Coding Agents" in content
    assert "Coding Agents!" not in content

    # The snapshot advanced; the next sweep finds nothing to do.
    res_second = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_second == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}


def test_collection_deletion_triggers_full_pass(tmp_path: Path):
    """A trashed collection (tombstoned, rows intact) re-derives via a full pass."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Deletion Target Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Gone Collection")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Deletion Target Title", conv_time,
        collection_key="COL1", collection_name="Gone Collection",
    )

    # Seed the snapshot while the collection still exists.
    sync_stale_metadata(zotero_dir=zotero_dir)

    _delete_collection(sqlite_path, collection_id=1)

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "member_of_collections: []" in content
    assert "Gone Collection" not in content


def test_collection_addition_empty_triggers_no_dispatch(tmp_path: Path):
    """Adding an empty collection updates nothing but persists the new snapshot."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Empty Addition Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Empty Addition Title", conv_time,
        collection_key=None, collection_name="",
    )

    # Seed the snapshot.
    sync_stale_metadata(zotero_dir=zotero_dir)

    _add_collection(sqlite_path, collection_id=2, key="COL2", name="Empty Collection")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}

    assert doc_path.read_text(encoding="utf-8").count("Empty Collection") == 0
    snapshot = _read_sync_state_value(cache_dir)
    assert snapshot is not None and "COL2" in snapshot


def test_collection_addition_populated_dispatches_members(tmp_path: Path):
    """Adding a collection that contains items dispatches exactly those bundles."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Populated Addition Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Populated Addition Title", conv_time,
        collection_key=None, collection_name="",
    )

    # Seed the snapshot.
    sync_stale_metadata(zotero_dir=zotero_dir)

    _add_collection(sqlite_path, collection_id=2, key="COL2", name="New Collection")
    _link_item(sqlite_path, collection_id=2, item_id=1)

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "New Collection" in content


def test_bootstrap_snapshot_self_heals_existing_drift(tmp_path: Path):
    """A missing snapshot self-heals drift once; an empty catalog triggers no pass."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    # (a) Non-empty collections + stale name on disk -> first sweep fixes it.
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Self Heal Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Healed Collection")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Self Heal Title", conv_time,
        collection_key="COL1", collection_name="Stale Collection Name",
    )
    assert _read_sync_state_value(cache_dir) is None

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    assert "Healed Collection" in doc_path.read_text(encoding="utf-8")
    assert "Stale Collection Name" not in doc_path.read_text(encoding="utf-8")
    assert _read_sync_state_value(cache_dir) is not None

    # (b) Fresh isolated profile: empty collections + no snapshot -> no full pass.
    zotero_dir2, sqlite_path2, cache_dir2 = _setup_env(tmp_path / "env2")

    _add_zotero_article(
        sqlite_path2, item_id=1, item_key="PARENT_A",
        title="Fresh Bundle A", creators=[("Bob", "Jones")],
        client_date_modified=mod_fresh,
    )
    _add_zotero_article(
        sqlite_path2, item_id=2, item_key="PARENT_B",
        title="Fresh Bundle B", creators=[("Carol", "White")],
        client_date_modified=mod_fresh,
    )
    _create_collection_bundle(
        cache_dir2, "ATTA", "PARENT_A", "Fresh Bundle A", conv_time,
        collection_key=None, collection_name="",
    )
    _create_collection_bundle(
        cache_dir2, "ATTB", "PARENT_B", "Fresh Bundle B", conv_time,
        collection_key=None, collection_name="",
    )
    assert _read_sync_state_value(cache_dir2) is None

    res_b = sync_stale_metadata(zotero_dir=zotero_dir2)
    # A full pass would have dispatched both bundles (their toc.json is missing);
    # zero updates proves the empty catalog took the no-dispatch path.
    assert res_b == {"total": 2, "updated": 0, "skipped": 2, "errored": 0}
    assert _read_sync_state_value(cache_dir2) == "{}"


def test_snapshot_not_advanced_on_dry_run_or_error(tmp_path: Path, monkeypatch):
    """The snapshot only advances on a real, error-free pass."""
    import zocrates.rag.frontmatter_refresher as fr

    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Guarded Snapshot Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Before Rename")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Guarded Snapshot Title", conv_time,
        collection_key="COL1", collection_name="Before Rename",
    )

    # Seed the snapshot.
    sync_stale_metadata(zotero_dir=zotero_dir)
    seeded = _read_sync_state_value(cache_dir)
    assert seeded is not None

    # (a) dry_run=True with a pending rename: snapshot must stay unchanged.
    _rename_collection(sqlite_path, collection_id=1, new_name="After Rename")
    res_dry = sync_stale_metadata(zotero_dir=zotero_dir, dry_run=True)
    assert res_dry == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    assert _read_sync_state_value(cache_dir) == seeded

    # (b) Errored pass: snapshot must stay unchanged even though the run is real.
    def _failing_refresh(**kwargs):
        return {"total": 1, "updated": 0, "skipped": 0, "errored": 1}

    monkeypatch.setattr(fr, "refresh_bundle_frontmatter", _failing_refresh)
    res_err = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res_err == {"total": 1, "updated": 0, "skipped": 0, "errored": 1}
    assert _read_sync_state_value(cache_dir) == seeded


def test_notes_and_metadata_bundles_are_not_dispatched(tmp_path: Path):
    """``text/note`` and ``text/zotero-metadata`` bundles stay out of sweep dispatch."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_stale = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    # A fresh PDF bundle keeps the sweep nonzero but timestamp-clean.
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT_PDF",
        title="Fresh PDF Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    pdf_doc = _create_collection_bundle(
        cache_dir, "ATT_PDF", "PARENT_PDF", "Fresh PDF Title", conv_time,
        collection_key=None, collection_name="",
    )

    # A note bundle whose parent timestamp is newer than its watermark: before the
    # content_type exclusion this was dispatched (and re-skipped) on every sweep.
    _add_zotero_article(
        sqlite_path, item_id=2, item_key="PARENT_NOTE",
        title="Note Parent Title", creators=[("Bob", "Jones")],
        client_date_modified=mod_stale,
    )
    note_doc = _create_note_bundle(cache_dir, "ATT_NOTE", "PARENT_NOTE", conv_time)
    note_mtime_before = note_doc.stat().st_mtime_ns

    # A metadata-only bundle whose parent timestamp is also newer than its watermark.
    _add_zotero_article(
        sqlite_path, item_id=3, item_key="PARENT_META",
        title="Metadata Parent Title", creators=[("Dana", "Gray")],
        client_date_modified=mod_stale,
    )
    meta_doc = _create_note_bundle(
        cache_dir, "ATT_META", "PARENT_META", conv_time, content_type="text/zotero-metadata"
    )
    meta_mtime_before = meta_doc.stat().st_mtime_ns

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    # total == 1 proves both non-refreshable rows were excluded from dispatch entirely.
    assert res == {"total": 1, "updated": 0, "skipped": 1, "errored": 0}

    assert note_doc.stat().st_mtime_ns == note_mtime_before
    assert meta_doc.stat().st_mtime_ns == meta_mtime_before
    assert "Note body content" in note_doc.read_text(encoding="utf-8")
    assert "Note body content" in meta_doc.read_text(encoding="utf-8")
    # The PDF bundle must also remain untouched (fresh timestamps, no catalog change).
    assert "Fresh PDF Title" in pdf_doc.read_text(encoding="utf-8")


def test_collection_rename_narrows_to_members_only(tmp_path: Path):
    """A rename dispatches only member bundles, never the whole corpus."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    # ATT1 belongs to COL1; ATT2 belongs to no collection and must never be touched.
    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT_MEMBER",
        title="Member Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_zotero_article(
        sqlite_path, item_id=2, item_key="PARENT_OUTSIDE",
        title="Outside Title", creators=[("Bob", "Jones")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Old Member Name")
    _link_item(sqlite_path, collection_id=1, item_id=1)

    member_doc = _create_collection_bundle(
        cache_dir, "ATT_MEMBER", "PARENT_MEMBER", "Member Title", conv_time,
        collection_key="COL1", collection_name="Old Member Name",
    )
    outside_doc = _create_collection_bundle(
        cache_dir, "ATT_OUTSIDE", "PARENT_OUTSIDE", "Outside Title", conv_time,
        collection_key=None, collection_name="",
    )

    # Seed the snapshot (bootstrap pass), then snapshot the outside bundle's state.
    sync_stale_metadata(zotero_dir=zotero_dir)
    outside_before = outside_doc.read_text(encoding="utf-8")
    outside_mtime_before = outside_doc.stat().st_mtime_ns

    _rename_collection(sqlite_path, collection_id=1, new_name="New Member Name")

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    # A regression that turned every catalog change into a full pass would report 2.
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    assert "New Member Name" in member_doc.read_text(encoding="utf-8")
    assert outside_doc.read_text(encoding="utf-8") == outside_before
    assert outside_doc.stat().st_mtime_ns == outside_mtime_before


def test_corrupt_snapshot_falls_back_to_full_pass_then_converges(tmp_path: Path):
    """An unparseable snapshot is treated as missing: one full pass, then quiet."""
    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Corrupt Snapshot Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL1", name="Repaired Collection")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Corrupt Snapshot Title", conv_time,
        collection_key="COL1", collection_name="Broken Name",
    )

    with _open_meta_db(cache_dir) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
            (_SYNC_STATE_COLLECTIONS_KEY, "not valid json"),
        )
        conn.commit()

    res = sync_stale_metadata(zotero_dir=zotero_dir)
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}
    assert "Repaired Collection" in doc_path.read_text(encoding="utf-8")

    snapshot = _read_sync_state_value(cache_dir)
    assert snapshot is not None and "COL1" in snapshot
    assert sync_stale_metadata(zotero_dir=zotero_dir) == {
        "total": 1, "updated": 0, "skipped": 1, "errored": 0
    }


def test_trashed_collection_dropped_by_direct_refresh(tmp_path: Path):
    """A soft-deleted collection is excluded when frontmatter is rebuilt directly.

    Zotero keeps the ``collections``/``collectionItems`` rows and writes a tombstone
    into ``deletedCollections``. Any rebuild path must filter it out, otherwise the
    deleted collection is re-emitted forever (the regression this locks in).
    """
    from zocrates.rag.frontmatter_refresher import refresh_bundle_frontmatter

    zotero_dir, sqlite_path, cache_dir = _setup_env(tmp_path)

    now = datetime.now(timezone.utc)
    conv_time = (now - timedelta(days=2)).isoformat()
    mod_fresh = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    _add_zotero_article(
        sqlite_path, item_id=1, item_key="PARENT1",
        title="Tombstone Title", creators=[("Alice", "Smith")],
        client_date_modified=mod_fresh,
    )
    _add_collection(sqlite_path, collection_id=1, key="COL_LIVE", name="Live Collection")
    _add_collection(sqlite_path, collection_id=2, key="COL_GONE", name="Trashed Collection")
    _link_item(sqlite_path, collection_id=1, item_id=1)
    _link_item(sqlite_path, collection_id=2, item_id=1)

    doc_path = _create_collection_bundle(
        cache_dir, "ATT1", "PARENT1", "Tombstone Title", conv_time,
        collection_key="COL_GONE", collection_name="Trashed Collection",
    )

    _delete_collection(sqlite_path, collection_id=2)

    res = refresh_bundle_frontmatter(zotero_dir=zotero_dir, target_keys=["ATT1"])
    assert res == {"total": 1, "updated": 1, "skipped": 0, "errored": 0}

    content = doc_path.read_text(encoding="utf-8")
    assert "Trashed Collection" not in content
    assert "COL_GONE" not in content
    # The surviving live collection is still recorded.
    assert "Live Collection" in content
    assert "COL_LIVE" in content
