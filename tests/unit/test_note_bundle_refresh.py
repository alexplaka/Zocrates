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
import yaml

from zocrates.rag.chunker import chunk_note_bundle_document
from zocrates.rag.document_processor import (
    DocumentProcessor,
    compose_note_bundle_document,
    materialize_note_bundle,
)
from zocrates.rag.library_syncer import LibrarySyncer
from zocrates.rag.zotero_db import ZoteroNote
from tests.unit.test_note_bundle_startup_sweep import _FakeNoteStore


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


def _configure_live_db(syncer: LibrarySyncer, *notes: ZoteroNote) -> MagicMock:
    """Configure a MagicMock DB with live revalidation returning the supplied notes."""
    notes_by_key = {note.note_key: note for note in notes}
    mock_db = MagicMock()
    mock_db.is_item_active.return_value = True
    mock_db.get_note_by_key.side_effect = lambda key: notes_by_key.get(key)
    mock_db.get_attachments.return_value = []
    mock_db.get_item.return_value = None
    syncer.db = mock_db
    return mock_db


@pytest.mark.asyncio
async def test_ingest_standalone_note_refreshes_existing_bundle(tmp_path: Path):
    """_ingest_standalone_note rebuilds a stale bundle and reindexes when snapshot mismatches."""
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

    syncer.store = _FakeNoteStore()
    fresh = ZoteroNote(
        note_id=301,
        note_key="ST_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="New Title",
        note_html="<p>New body.</p>",
    )
    _configure_live_db(syncer, fresh)
    result = await syncer._ingest_standalone_note(fresh, force=False)
    assert result == "processed"

    doc = (note_dir / "document.md").read_text(encoding="utf-8")
    assert "New body." in doc
    assert 'title: "New Title"' in doc
    assert len(syncer.store.ingest_calls) == 1
    extra = syncer.store.ingest_calls[0][3]
    assert extra["is_standalone"] is True
    assert extra["parent_item_key"] == ""


@pytest.mark.asyncio
async def test_ingest_child_note_refreshes_existing_bundle(tmp_path: Path):
    """_ingest_item rebuilds a stale child bundle and preserves parent linkage in the index."""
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

    edited = ZoteroNote(
        note_id=201,
        note_key="CHILD_NOTE",
        parent_item_id=1,
        parent_item_key="PARENT1",
        title="Child Note",
        note_html="<p>Edited child body.</p>",
    )
    mock_db = _configure_live_db(syncer, edited)
    syncer.store = _FakeNoteStore()
    mock_db.get_notes_for_item.return_value = [edited]

    result = await syncer._ingest_item(1, "PARENT1", "Parent Title", force=False)
    assert result == "processed"

    doc = (note_dir / "document.md").read_text(encoding="utf-8")
    assert "Edited child body." in doc
    extra = syncer.store.ingest_calls[0][3]
    assert extra["parent_item_key"] == "PARENT1"
    assert extra["is_standalone"] is False


@pytest.mark.asyncio
async def test_ingest_note_exact_snapshot_skips_with_zero_writes(tmp_path: Path):
    """A current exact snapshot skips rebuilding with no store ingest call."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)
    note = ZoteroNote(
        note_id=302,
        note_key="SKIP_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="Skip Note",
        note_html="<p>Stable body.</p>",
    )
    materialize_note_bundle(note, syncer, cache_dir)
    store = _FakeNoteStore()
    syncer.store = store
    _configure_live_db(syncer, note)
    parts = compose_note_bundle_document(note)
    chunks = chunk_note_bundle_document(parts.full_doc, document_title=parts.title)
    store.seed_note_rows(note, chunks)
    store.ingest_calls.clear()

    result = await syncer._ingest_note(note, force=False)
    assert result == "skipped"
    assert store.ingest_calls == []


@pytest.mark.asyncio
async def test_ingest_note_stale_text_or_missing_field_triggers_rebuild(tmp_path: Path):
    """Stale stored text or a missing required metadata field forces delete-and-rebuild."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)
    note = ZoteroNote(
        note_id=303,
        note_key="STALE_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="Stale Note",
        note_html="<p>Current body.</p>",
    )
    materialize_note_bundle(note, syncer, cache_dir)
    store = _FakeNoteStore()
    syncer.store = store
    _configure_live_db(syncer, note)
    parts = compose_note_bundle_document(note)
    chunks = chunk_note_bundle_document(parts.full_doc, document_title=parts.title)
    store.seed_note_rows(note, chunks)
    store.ingest_calls.clear()
    # Stale text hash with identical metadata
    store.rows[note.note_key]["chroma_rows"][0]["text_sha256"] = "deadbeef"
    result = await syncer._ingest_note(note, force=False)
    assert result == "processed"
    assert len(store.ingest_calls) == 1

    # Missing required field on next pass
    store.ingest_calls.clear()
    store.rows[note.note_key]["chroma_rows"][0]["metadata"].pop("note_index_version")
    result = await syncer._ingest_note(note, force=False)
    assert result == "processed"
    assert len(store.ingest_calls) == 1


@pytest.mark.asyncio
async def test_ingest_note_materialization_failure_aborts_preserving_old_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Bundle materialization/verification failure aborts index mutation and preserves old rows."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)
    note = ZoteroNote(
        note_id=304,
        note_key="ABORT_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="Abort Note",
        note_html="<p>Body.</p>",
    )
    store = _FakeNoteStore()
    syncer.store = store
    _configure_live_db(syncer, note)
    sentinel = {
        "chroma_rows": [{"id": "ABORT_NOTE::0", "text_sha256": "old", "metadata": {"x": 1}}],
        "chunk_meta_rows": {"ABORT_NOTE::0": {"chunk_id": "ABORT_NOTE::0"}},
        "fts_rows": [("ABORT_NOTE::0", "ABORT_NOTE", "old")],
    }
    store.rows[note.note_key] = sentinel

    def _fail_materialize(*args, **kwargs):
        raise RuntimeError("disk write failed")

    monkeypatch.setattr(
        "zocrates.rag.library_syncer.materialize_note_bundle", _fail_materialize
    )
    with pytest.raises(RuntimeError, match="disk write failed"):
        await syncer._ingest_standalone_note(note)

    assert store.rows[note.note_key] == sentinel
    assert store.ingest_calls == []
    assert store.delete_calls == []


def test_compose_note_bundle_escapes_yaml_title():
    """Quotes, backslashes, newlines, and control characters round-trip via YAML."""
    title = 'Quoted "title" \\ path:\nsecond line\t\x01 end'
    note = ZoteroNote(
        note_id=306,
        note_key="ESCAPE_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title=title,
        note_html="<p>Escaped title body.</p>",
    )
    parts = compose_note_bundle_document(note)
    assert parts.title == title
    assert 'title: "Quoted \\"title\\"' in parts.full_doc
    fm_block = parts.full_doc.split("---\n", 2)[1]
    parsed = yaml.safe_load(fm_block)
    assert parsed["title"] == title
    assert parsed["item_key"] == "ESCAPE_NOTE"
    assert parsed["parent_item_key"] == ""
    assert parsed["source"]["path"] == "zotero://note/ESCAPE_NOTE"


@pytest.mark.asyncio
async def test_refresh_note_bundles_reconciles_index_even_when_bundle_current(tmp_path: Path):
    """A legacy/missing index reconciles on the sweep even when the bundle is already current."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True)
    syncer = _make_syncer(tmp_path, cache_dir)
    note = ZoteroNote(
        note_id=305,
        note_key="LEGACY_NOTE",
        parent_item_id=None,
        parent_item_key=None,
        title="Legacy Note",
        note_html="<p>Legacy body.</p>",
    )
    materialize_note_bundle(note, syncer, cache_dir)
    mock_db = _configure_live_db(syncer, note)
    mock_db.get_all_notes.return_value = [note]
    syncer.store = _FakeNoteStore()

    res = syncer.refresh_note_bundles()
    assert res["skipped"] == 1
    assert res["indexed"] == 1
    assert len(syncer.store.ingest_calls) == 1
