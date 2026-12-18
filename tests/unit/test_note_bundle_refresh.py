"""Unit tests for note bundle refresh on sync (Work Unit 1: A + B).

Verifies:
- Staleness predicate covers parent linkage and title drift, not just HTML hash.
- Unchanged notes hit the idempotent fast path with zero file/metadata churn.
- Ingest paths materialize existing note bundles even when force=False and the
  note is already indexed (the existence gate is gone).
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zocrates.rag.document_processor import (
    DocumentProcessor,
    materialize_note_bundle,
)
from zocrates.rag.library_syncer import LibrarySyncer
from zocrates.rag.zotero_db import ZoteroNote


def _make_syncer(tmp_path: Path, cache_dir: Path) -> LibrarySyncer:
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir(exist_ok=True)
    sqlite_file = zotero_dir / "zotero.sqlite"
    sqlite_file.touch()
    syncer = LibrarySyncer(zotero_data_dir=zotero_dir, sqlite_path=sqlite_file)
    syncer.processor = DocumentProcessor(cache_dir)
    return syncer


def test_materialize_note_bundle_refreshes_on_parent_change(tmp_path: Path):
    """Re-parenting with identical HTML must rebuild the bundle."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)

    note = ZoteroNote(
        note_id=1,
        note_key="NOTE_PARENT",
        parent_item_id=None,
        parent_item_key=None,
        title="Research Note",
        note_html="<p>Stable note body.</p>",
    )
    note_dir, _ = materialize_note_bundle(note, syncer, cache_dir)
    assert 'parent_item_key: ""' in (note_dir / "document.md").read_text(encoding="utf-8")
    assert syncer.processor.get_metadata("NOTE_PARENT")["parent_item_key"] is None

    reparented = ZoteroNote(
        note_id=1,
        note_key="NOTE_PARENT",
        parent_item_id=10,
        parent_item_key="HCZLU22L",
        title="Research Note",
        note_html="<p>Stable note body.</p>",
    )
    note_dir, resolved_key = materialize_note_bundle(reparented, syncer, cache_dir)
    assert resolved_key == "NOTE_PARENT"
    doc = (note_dir / "document.md").read_text(encoding="utf-8")
    assert 'parent_item_key: "HCZLU22L"' in doc
    assert syncer.processor.get_metadata("NOTE_PARENT")["parent_item_key"] == "HCZLU22L"


def test_materialize_note_bundle_refreshes_on_title_change_only(tmp_path: Path):
    """A title-only edit with identical HTML must rebuild the bundle."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)

    note = ZoteroNote(
        note_id=1,
        note_key="NOTE_TITLE",
        parent_item_id=None,
        parent_item_key=None,
        title="Zocrates Note (9/21/2026)",
        note_html="<p>Stable note body.</p>",
    )
    note_dir, _ = materialize_note_bundle(note, syncer, cache_dir)
    assert 'title: "Zocrates Note (9/21/2026)"' in (note_dir / "document.md").read_text(
        encoding="utf-8"
    )

    renamed = ZoteroNote(
        note_id=1,
        note_key="NOTE_TITLE",
        parent_item_id=None,
        parent_item_key=None,
        title="Coding Agents Note (9/21/2026)",
        note_html="<p>Stable note body.</p>",
    )
    note_dir, _ = materialize_note_bundle(renamed, syncer, cache_dir)
    assert 'title: "Coding Agents Note (9/21/2026)"' in (note_dir / "document.md").read_text(
        encoding="utf-8"
    )
    assert syncer.processor.get_metadata("NOTE_TITLE")["title"] == "Coding Agents Note (9/21/2026)"


def test_materialize_note_bundle_noop_when_unchanged(tmp_path: Path):
    """Unchanged content/parent/title returns early with no churn."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)

    note = ZoteroNote(
        note_id=1,
        note_key="NOTE_NOOP",
        parent_item_id=10,
        parent_item_key="PARENT10",
        title="Unchanged Note",
        note_html="<p>Unchanged body.</p>",
    )
    note_dir, _ = materialize_note_bundle(note, syncer, cache_dir)
    doc_path = note_dir / "document.md"
    mtime_before = doc_path.stat().st_mtime_ns
    converted_at_before = syncer.processor.get_metadata("NOTE_NOOP")["converted_at"]

    materialize_note_bundle(note, syncer, cache_dir)

    assert doc_path.stat().st_mtime_ns == mtime_before
    assert syncer.processor.get_metadata("NOTE_NOOP")["converted_at"] == converted_at_before


@pytest.mark.asyncio
async def test_ingest_standalone_note_refreshes_existing_bundle(tmp_path: Path):
    """_ingest_standalone_note rebuilds an existing stale bundle even with force=False."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)

    stale = ZoteroNote(
        note_id=301,
        note_key="ST_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="Old Title",
        note_html="<p>Old body.</p>",
    )
    note_dir, _ = materialize_note_bundle(stale, syncer, cache_dir)
    assert "Old body." in (note_dir / "document.md").read_text(encoding="utf-8")

    syncer.db = MagicMock()
    syncer.store = MagicMock()
    syncer.store.is_ingested.return_value = True

    fresh = ZoteroNote(
        note_id=301,
        note_key="ST_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="New Title",
        note_html="<p>New body.</p>",
    )
    result = await syncer._ingest_standalone_note(fresh, force=False)
    assert result == "skipped"

    doc = (note_dir / "document.md").read_text(encoding="utf-8")
    assert "New body." in doc
    assert 'title: "New Title"' in doc
    syncer.store.ingest_document.assert_not_called()


@pytest.mark.asyncio
async def test_ingest_child_note_refreshes_existing_bundle(tmp_path: Path):
    """_ingest_item rebuilds an existing stale child note bundle even with force=False."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)

    stale = ZoteroNote(
        note_id=201,
        note_key="CHILD_NOTE",
        parent_item_id=1,
        parent_item_key="PARENT1",
        title="Child Note",
        note_html="<p>Old child body.</p>",
    )
    note_dir, _ = materialize_note_bundle(stale, syncer, cache_dir)
    assert "Old child body." in (note_dir / "document.md").read_text(encoding="utf-8")

    syncer.db = MagicMock()
    syncer.db.get_attachments.return_value = []
    syncer.db.get_item.return_value = None
    syncer.store = MagicMock()
    syncer.store.is_ingested.return_value = True

    edited = ZoteroNote(
        note_id=201,
        note_key="CHILD_NOTE",
        parent_item_id=1,
        parent_item_key="PARENT1",
        title="Child Note",
        note_html="<p>Edited child body.</p>",
    )
    syncer.db.get_notes_for_item.return_value = [edited]

    result = await syncer._ingest_item(1, "PARENT1", "Parent Title", force=False)
    assert result == "skipped"

    doc = (note_dir / "document.md").read_text(encoding="utf-8")
    assert "Edited child body." in doc
    syncer.store.ingest_document.assert_not_called()
