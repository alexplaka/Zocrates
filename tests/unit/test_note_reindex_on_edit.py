"""Unit tests for note re-indexing on sync/edit (Work Unit 3).

Covers exact snapshot matching, source-span note chunking integration, bundle
byte parity, embed-before-delete rebuilds, per-note locking/purge serialization,
live revalidation, cancellation, and real Chroma/FTS convergence.
"""

import asyncio
import copy
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from zocrates.rag.chunker import chunk_note_bundle_document
from zocrates.rag.document_processor import (
    DocumentProcessor,
    compose_note_bundle_document,
    materialize_note_bundle,
    note_bundle_has_indexable_content,
    resolve_note_title,
)
from zocrates.rag.library_syncer import (
    LibrarySyncer,
    build_expected_note_index_record,
    build_note_index_extra_metadata,
    index_matches_note_snapshot,
)
from zocrates.rag.vector_store import VectorStore, _open_fts_db
from zocrates.rag.zotero_db import ZoteroDB, ZoteroNote
from tests.unit.test_note_bundle_startup_sweep import (
    _FakeNoteStore,
    _add_zotero_note,
    _init_mock_zotero_db,
    _mark_deleted,
)


class _TrackingRLock:
    """Reentrant lock wrapper exposing deterministic acquisition ordering signals."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._depth = 0
        self.acquire_attempted = threading.Event()
        self.acquired = threading.Event()
        self.owners: list[int] = []

    def reset_signals(self) -> None:
        self.acquire_attempted.clear()
        self.acquired.clear()

    def __enter__(self) -> "_TrackingRLock":
        self.acquire_attempted.set()
        self._lock.acquire()
        with self._state_lock:
            if self._depth == 0:
                self.owners.append(threading.get_ident())
            self._depth += 1
        self.acquired.set()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        with self._state_lock:
            self._depth -= 1
        self._lock.release()
        return False


class CountingEmbedder:
    """Deterministic fake embedder tracking call/text counts and injectable failures."""

    _model_name = "note-test-model"
    dimension = 8

    def __init__(self) -> None:
        self.calls = 0
        self.embedded_texts = 0
        self.fail_next = False
        self.dimension_override: int | None = None

    def __call__(self, texts, **kwargs):
        self.calls += 1
        self.embedded_texts += len(texts)
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated embedding failure")
        dim = self.dimension_override or self.dimension
        return [[0.1] * dim for _ in texts]


def _add_parent(sqlite_path: Path, item_id: int, key: str, title: str = "Parent Title") -> None:
    import sqlite3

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


def _set_parent_title(sqlite_path: Path, item_id: int, title: str) -> None:
    import sqlite3

    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)",
            (item_id, title),
        )
        conn.commit()


def _remove_deleted(sqlite_path: Path, item_id: int) -> None:
    import sqlite3

    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute("DELETE FROM deletedItems WHERE itemID = ?", (item_id,))
        conn.commit()


def _make_note_syncer(
    tmp_path: Path, *, real_store: bool = True
) -> tuple[LibrarySyncer, CountingEmbedder | None, object, Path, Path]:
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = zotero_dir / "zotero.sqlite"
    storage_dir = zotero_dir / "storage"
    storage_dir.mkdir(exist_ok=True)
    _init_mock_zotero_db(sqlite_path)

    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    cache_dir.mkdir(parents=True, exist_ok=True)

    syncer = LibrarySyncer.__new__(LibrarySyncer)
    syncer._zotero_data_dir = zotero_dir
    syncer.db = ZoteroDB(sqlite_path, storage_dir)
    syncer.processor = DocumentProcessor(cache_dir)
    embedder = None
    if real_store:
        embedder = CountingEmbedder()
        store = VectorStore(
            chroma_dir=zotero_dir / "zocrates-data" / "chroma",
            fts_db_path=zotero_dir / "zocrates-data" / "fts_index.db",
            embedder=embedder,
        )
    else:
        store = _FakeNoteStore()
    syncer.store = store
    return syncer, embedder, store, cache_dir, sqlite_path


def _add_note(
    sqlite_path: Path,
    note_id: int,
    key: str,
    title: str,
    note_html: str,
    parent_item_id: int | None = None,
) -> None:
    _add_zotero_note(sqlite_path, note_id, key, title, note_html, parent_item_id)


def _expected_note(
    syncer: LibrarySyncer,
    note_key: str,
    *,
    max_chars: int | None = None,
    overlap_chars: int | None = None,
):
    from zocrates.config import CHUNK_MAX_CHARS, CHUNK_OVERLAP_CHARS

    live = syncer.db.get_note_by_key(note_key)
    assert live is not None
    parts = compose_note_bundle_document(live)
    chunks = chunk_note_bundle_document(
        parts.full_doc,
        document_title=parts.title,
        max_chars=max_chars if max_chars is not None else CHUNK_MAX_CHARS,
        overlap_chars=overlap_chars if overlap_chars is not None else CHUNK_OVERLAP_CHARS,
    )
    extra = build_note_index_extra_metadata(live, parts.title, parts.source_hash)
    expected = build_expected_note_index_record(live.note_key, live.note_id, chunks, extra)
    return live, parts, chunks, extra, expected


def _keyword_hits(store: VectorStore, query: str, item_key: str) -> list[str]:
    return [
        cid
        for cid, _rank in store._keyword_search_with_ranks(
            query, top_k=10, item_key_filter=[item_key]
        )
    ]


def test_sweep_reindexes_edited_note_updates_fts_added_and_removed_phrases(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "EDIT_NOTE", "Edit Note", "<p>Initial uniquebefore phrase.</p>")

    res = syncer.refresh_note_bundles()
    assert res["refreshed"] == 1
    assert res["indexed"] == 1
    assert embedder.calls == 1
    assert _keyword_hits(store, "uniquebefore", "EDIT_NOTE")
    assert not _keyword_hits(store, "uniqueafter", "EDIT_NOTE")

    _add_note(sqlite_path, 10, "EDIT_NOTE", "Edit Note", "<p>Updated uniqueafter phrase.</p>")
    res2 = syncer.refresh_note_bundles()
    assert res2["refreshed"] == 1
    assert res2["indexed"] == 1
    assert _keyword_hits(store, "uniqueafter", "EDIT_NOTE")
    assert not _keyword_hits(store, "uniquebefore", "EDIT_NOTE")
    _, _, _, _, expected = _expected_note(syncer, "EDIT_NOTE")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("EDIT_NOTE"))


def test_sweep_second_run_skips_with_zero_embeddings(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "SKIP_NOTE", "Skip Note", "<p>Stable content phrase.</p>")
    first = syncer.refresh_note_bundles()
    assert first["indexed"] == 1
    calls_after_first = embedder.calls
    texts_after_first = embedder.embedded_texts
    snapshot_after_first = copy.deepcopy(store.get_note_index_snapshot("SKIP_NOTE"))
    doc_path = cache_dir / "SKIP_NOTE" / "document.md"
    mtime = doc_path.stat().st_mtime_ns

    second = syncer.refresh_note_bundles()
    assert second["skipped"] == 1
    assert second["refreshed"] == 0
    assert second["indexed"] == 0
    assert second["index_skipped"] == 1
    assert embedder.calls == calls_after_first
    assert embedder.embedded_texts == texts_after_first
    assert store.get_note_index_snapshot("SKIP_NOTE") == snapshot_after_first
    assert doc_path.stat().st_mtime_ns == mtime


def test_legacy_note_without_note_metadata_reindexes_once(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "LEGACY_N", "Legacy Note", "<p>Legacy body phrase.</p>")
    note = syncer.db.get_note_by_key("LEGACY_N")
    materialize_note_bundle(note, syncer)
    parts = compose_note_bundle_document(note)
    chunks = chunk_note_bundle_document(parts.full_doc, document_title=parts.title)
    # Write legacy rows lacking required note metadata/version.
    store.ingest_document(
        "LEGACY_N",
        10,
        chunks,
        {"content_type": "text/note", "is_note": True, "parent_item_key": ""},
    )
    embedder.calls = 0
    embedder.embedded_texts = 0

    first = syncer.refresh_note_bundles()
    assert first["skipped"] == 1
    assert first["indexed"] == 1
    assert embedder.calls == 1
    _, _, _, _, expected = _expected_note(syncer, "LEGACY_N")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("LEGACY_N"))

    calls_after = embedder.calls
    second = syncer.refresh_note_bundles()
    assert second["indexed"] == 0
    assert second["index_skipped"] == 1
    assert embedder.calls == calls_after


def test_title_parent_standalone_changes_rebuild_headings_and_metadata_both_stores(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "PARENT_ONE", "Parent One")
    _add_parent(sqlite_path, 2, "PARENT_TWO", "Parent Two")
    _add_note(sqlite_path, 10, "CHANGE_N", "Title One", "<p>Body phrase.</p>", parent_item_id=1)

    assert syncer.refresh_note_bundles()["indexed"] == 1
    snap = store.get_note_index_snapshot("CHANGE_N")
    meta0 = snap["chroma_rows"][0]["metadata"]
    cm0 = snap["chunk_meta_rows"]["CHANGE_N::0"]
    assert meta0["document_title"] == "Title One"
    assert meta0["heading"] == "Title One"
    assert cm0["heading"] == "Title One"
    assert meta0["parent_item_key"] == "PARENT_ONE"
    assert meta0["is_standalone"] is False
    assert cm0["parent_item_key"] == "PARENT_ONE"
    assert embedder.calls == 1

    # Title change only
    _add_note(sqlite_path, 10, "CHANGE_N", "Title Two", "<p>Body phrase.</p>", parent_item_id=1)
    res = syncer.refresh_note_bundles()
    assert res["refreshed"] == 1 and res["indexed"] == 1
    snap = store.get_note_index_snapshot("CHANGE_N")
    meta0 = snap["chroma_rows"][0]["metadata"]
    cm0 = snap["chunk_meta_rows"]["CHANGE_N::0"]
    assert meta0["document_title"] == "Title Two"
    assert meta0["heading"] == "Title Two"
    assert cm0["heading"] == "Title Two"
    assert embedder.calls == 2

    # Reparent to another parent
    _add_note(sqlite_path, 10, "CHANGE_N", "Title Two", "<p>Body phrase.</p>", parent_item_id=2)
    assert syncer.refresh_note_bundles()["indexed"] == 1
    snap = store.get_note_index_snapshot("CHANGE_N")
    assert snap["chroma_rows"][0]["metadata"]["parent_item_key"] == "PARENT_TWO"
    assert snap["chunk_meta_rows"]["CHANGE_N::0"]["parent_item_key"] == "PARENT_TWO"

    # Become standalone
    _add_note(sqlite_path, 10, "CHANGE_N", "Title Two", "<p>Body phrase.</p>", parent_item_id=None)
    assert syncer.refresh_note_bundles()["indexed"] == 1
    snap = store.get_note_index_snapshot("CHANGE_N")
    meta0 = snap["chroma_rows"][0]["metadata"]
    cm0 = snap["chunk_meta_rows"]["CHANGE_N::0"]
    assert meta0["parent_item_key"] == ""
    assert cm0["parent_item_key"] == ""
    assert meta0["is_standalone"] is True
    doc = (cache_dir / "CHANGE_N" / "document.md").read_text(encoding="utf-8")
    assert 'parent_item_key: ""' in doc


def test_blank_none_whitespace_titles_and_parent_rename_canonical_behavior(tmp_path: Path):
    for raw in (None, "", "   ", "\t\n"):
        note = ZoteroNote(1, "K", None, None, raw, "<p>x</p>")
        assert resolve_note_title(note) == "Note"
    titled = ZoteroNote(1, "K", None, None, "  Canonical Title  ", "<p>x</p>")
    assert resolve_note_title(titled) == "Canonical Title"

    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "P_RENAME", "Old Parent Title")
    _add_note(sqlite_path, 10, "WS_NOTE", "   ", "<p>Whitespace title body.</p>", parent_item_id=1)

    first = syncer.refresh_note_bundles()
    assert first["refreshed"] == 1 and first["indexed"] == 1
    doc = (cache_dir / "WS_NOTE" / "document.md").read_text(encoding="utf-8")
    assert 'title: "Note"' in doc
    assert "\n# Note\n" in doc
    snap = store.get_note_index_snapshot("WS_NOTE")
    assert snap["chroma_rows"][0]["metadata"]["document_title"] == "Note"
    assert snap["chroma_rows"][0]["metadata"]["heading"] == "Note"
    assert snap["chunk_meta_rows"]["WS_NOTE::0"]["heading"] == "Note"

    # Renaming the parent item does not change the canonical note title/bundle.
    _set_parent_title(sqlite_path, 1, "Renamed Parent Title")
    calls_before = embedder.calls
    second = syncer.refresh_note_bundles()
    assert second["skipped"] == 1 and second["index_skipped"] == 1
    assert embedder.calls == calls_before
    snap2 = store.get_note_index_snapshot("WS_NOTE")
    assert snap2["chroma_rows"][0]["metadata"]["document_title"] == "Note"
    assert 'title: "Note"' in (cache_dir / "WS_NOTE" / "document.md").read_text(encoding="utf-8")


def test_empty_and_heading_only_note_clears_then_second_sweep_skips(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "EMPTY_N", "Empty Note", "<p>First content phrase.</p>")
    _add_note(sqlite_path, 11, "HEAD_N", "Heading Note", "<p>Second content phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 2
    assert store.is_ingested("EMPTY_N") and store.is_ingested("HEAD_N")

    _add_note(sqlite_path, 10, "EMPTY_N", "Empty Note", "<p></p>")
    _add_note(sqlite_path, 11, "HEAD_N", "Heading Note", "<h1>Only Heading</h1>")
    cleared = syncer.refresh_note_bundles()
    assert cleared["cleared"] == 2
    assert cleared["indexed"] == 0
    assert cleared["index_errored"] == 0
    assert not store.is_ingested("EMPTY_N")
    assert not store.is_ingested("HEAD_N")
    assert store.get_note_index_snapshot("EMPTY_N")["chroma_rows"] == []
    assert store.get_note_index_snapshot("HEAD_N")["chroma_rows"] == []

    calls_before = embedder.calls
    second = syncer.refresh_note_bundles()
    assert second["cleared"] == 0
    assert second["index_skipped"] == 2
    assert second["indexed"] == 0
    assert embedder.calls == calls_before


def test_nonempty_body_zero_chunks_aborts_before_delete(tmp_path: Path, monkeypatch):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "ZERO_N", "Zero Note", "<p>Initial content.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    snapshot_before = store.get_note_index_snapshot("ZERO_N")

    _add_note(sqlite_path, 10, "ZERO_N", "Zero Note", "<p>Non-empty updated body.</p>")
    monkeypatch.setattr(
        "zocrates.rag.library_syncer.chunk_note_bundle_document", lambda *a, **k: []
    )
    res = syncer.refresh_note_bundles()
    assert res["index_errored"] == 1
    assert res["indexed"] == 0
    assert res["cleared"] == 0
    assert store.get_note_index_snapshot("ZERO_N") == snapshot_before


def test_unmatched_chunk_or_span_error_aborts_before_delete(tmp_path: Path, monkeypatch):
    from zocrates.rag.chunker import ChunkSpanError

    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "SPAN_N", "Span Note", "<p>Initial content.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    snapshot_before = store.get_note_index_snapshot("SPAN_N")

    _add_note(sqlite_path, 10, "SPAN_N", "Span Note", "<p>Changed content.</p>")

    def _raise_span(*args, **kwargs):
        raise ChunkSpanError("unmapped note chunk")

    monkeypatch.setattr(
        "zocrates.rag.library_syncer.chunk_note_bundle_document", _raise_span
    )
    res = syncer.refresh_note_bundles()
    assert res["index_errored"] == 1
    assert store.get_note_index_snapshot("SPAN_N") == snapshot_before

    # Non-contiguous chunk indices are rejected by expected-record builder too.
    monkeypatch.undo()
    from zocrates.rag.chunker import ChunkResult

    bad_chunks = [
        ChunkResult(text="a", heading_path=[], chunk_index=0),
        ChunkResult(text="b", heading_path=[], chunk_index=2),
    ]
    with pytest.raises(ChunkSpanError):
        build_expected_note_index_record("SPAN_N", 10, bad_chunks, {"is_note": True})
    assert store.get_note_index_snapshot("SPAN_N") == snapshot_before


def test_expected_record_builder_rejects_non_integer_chunk_indices():
    from zocrates.rag.chunker import ChunkResult, ChunkSpanError

    for bad_indices in ([False, True], [0.0, 1.0], [0, True], [0, 1.0]):
        bad_chunks = [
            ChunkResult(text=f"chunk {i}", heading_path=[], chunk_index=idx)
            for i, idx in enumerate(bad_indices)
        ]
        with pytest.raises(ChunkSpanError, match="contiguous integers"):
            build_expected_note_index_record(
                "TYPE_N", 10, bad_chunks, {"is_note": True}
            )

    valid_chunks = [
        ChunkResult(text="a", heading_path=[], chunk_index=0),
        ChunkResult(text="b", heading_path=[], chunk_index=1),
    ]
    record = build_expected_note_index_record(
        "TYPE_N", 10, valid_chunks, {"is_note": True}
    )
    assert set(record["chroma_rows"]) == {"TYPE_N::0", "TYPE_N::1"}
    assert record["chunk_meta_rows"]["TYPE_N::1"]["chunk_index"] == 1


def test_negative_overlap_aborts_before_store_mutation(tmp_path: Path, monkeypatch):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "NEG_N", "Negative Overlap", "<p>oldnegonly phrase body.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    old_snapshot = copy.deepcopy(store.get_note_index_snapshot("NEG_N"))
    calls_before = embedder.calls

    _add_note(sqlite_path, 10, "NEG_N", "Negative Overlap", "<p>newnegonly phrase body.</p>")
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_OVERLAP_CHARS", -20)
    res = syncer.refresh_note_bundles()
    assert res["index_errored"] == 1
    assert res["indexed"] == 0
    assert embedder.calls == calls_before
    assert store.get_note_index_snapshot("NEG_N") == old_snapshot
    assert _keyword_hits(store, "oldnegonly", "NEG_N")
    assert not _keyword_hits(store, "newnegonly", "NEG_N")


def test_stale_text_with_identical_metadata_triggers_rebuild(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "STALE_TXT", "Stale Text", "<p>Canonical original phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, _, _, _, expected = _expected_note(syncer, "STALE_TXT")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("STALE_TXT"))

    # Mutate only stored Chroma document text (metadata identical).
    store.update_chunk_text_preserve_vector("STALE_TXT::0", "Stale mutated text")
    snap_stale = store.get_note_index_snapshot("STALE_TXT")
    assert index_matches_note_snapshot(expected, snap_stale) is False
    calls_before = embedder.calls
    res = syncer.refresh_note_bundles()
    assert res["indexed"] == 1
    assert res["index_skipped"] == 0
    assert embedder.calls == calls_before + 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("STALE_TXT"))

    # Mutate FTS chunk_text only while keeping metadata/ids identical.
    with _open_fts_db(store.fts_path) as conn:
        conn.execute(
            "UPDATE chunks_fts SET chunk_text = ? WHERE chunk_id = ?",
            ("Stale fts text", "STALE_TXT::0"),
        )
        conn.commit()
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("STALE_TXT")) is False
    res2 = syncer.refresh_note_bundles()
    assert res2["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("STALE_TXT"))


def test_wrong_chunk_id_missing_required_field_duplicate_fts_row_trigger_rebuild(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "CORRUPT_N", "Corrupt Note", "<p>Canonical body phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, parts, chunks, extra, expected = _expected_note(syncer, "CORRUPT_N")

    # Wrong chunk_id in chunk_meta
    with _open_fts_db(store.fts_path) as conn:
        conn.execute(
            "UPDATE chunk_meta SET chunk_id = ? WHERE chunk_id = ?",
            ("CORRUPT_N::99", "CORRUPT_N::0"),
        )
        conn.commit()
    assert syncer.refresh_note_bundles()["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("CORRUPT_N"))

    # Missing required note metadata fields (legacy generic row)
    store.ingest_document(
        "CORRUPT_N",
        10,
        chunks,
        {"content_type": "text/note", "is_note": True, "parent_item_key": ""},
    )
    assert syncer.refresh_note_bundles()["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("CORRUPT_N"))

    # Duplicate FTS row
    with _open_fts_db(store.fts_path) as conn:
        conn.execute(
            "INSERT INTO chunks_fts (chunk_id, item_key, chunk_text) VALUES (?, ?, ?)",
            ("CORRUPT_N::0", "CORRUPT_N", chunks[0].text),
        )
        conn.commit()
    assert len(store.get_note_index_snapshot("CORRUPT_N")["fts_rows"]) == 2
    assert syncer.refresh_note_bundles()["indexed"] == 1
    assert len(store.get_note_index_snapshot("CORRUPT_N")["fts_rows"]) == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("CORRUPT_N"))


def test_snapshot_exact_scalar_types_chroma_and_chunk_meta(tmp_path: Path, monkeypatch):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "TYPE_N", "Type Note", "<p>Type body phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, _, _, _, expected = _expected_note(syncer, "TYPE_N")
    snap = store.get_note_index_snapshot("TYPE_N")
    assert index_matches_note_snapshot(expected, snap)

    # Direct chunk_meta wrong-type mismatches: bool/int and float/int.
    wrong_chunk_index = copy.deepcopy(snap)
    wrong_chunk_index["chunk_meta_rows"]["TYPE_N::0"]["chunk_index"] = False
    assert index_matches_note_snapshot(expected, wrong_chunk_index) is False
    wrong_item_id = copy.deepcopy(snap)
    wrong_item_id["chunk_meta_rows"]["TYPE_N::0"]["item_id"] = float(
        wrong_item_id["chunk_meta_rows"]["TYPE_N::0"]["item_id"]
    )
    assert index_matches_note_snapshot(expected, wrong_item_id) is False

    # Direct Chroma metadata wrong-type mismatches: bool/int and int/bool.
    for field, wrong_value in (
        ("is_note", 1),
        ("note_index_version", True),
        ("is_standalone", 0),
    ):
        wrong_chroma = copy.deepcopy(snap)
        wrong_chroma["chroma_rows"][0]["metadata"][field] = wrong_value
        assert index_matches_note_snapshot(expected, wrong_chroma) is False

    # Real-store Chroma type swaps trigger sweep rebuild and converge.
    chroma_row = snap["chroma_rows"][0]
    corrupted_metadata = {
        **chroma_row["metadata"],
        "is_note": 1,
        "note_index_version": True,
        "is_standalone": 0,
    }
    store._collection.update(ids=[chroma_row["id"]], metadatas=[corrupted_metadata])
    corrupted_snap = store.get_note_index_snapshot("TYPE_N")
    assert type(corrupted_snap["chroma_rows"][0]["metadata"]["is_note"]) is int
    assert index_matches_note_snapshot(expected, corrupted_snap) is False
    res = syncer.refresh_note_bundles()
    assert res["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("TYPE_N"))
    second = syncer.refresh_note_bundles()
    assert second["index_skipped"] == 1 and second["indexed"] == 0

    # Injected chunk_meta wrong-type snapshot row triggers sweep rebuild and converges.
    real_snapshot = store.get_note_index_snapshot
    injected = {"triggered": False}

    def _inject_wrong_type(item_key):
        snap_result = real_snapshot(item_key)
        if item_key == "TYPE_N" and not injected["triggered"]:
            row = snap_result["chunk_meta_rows"]["TYPE_N::0"]
            row["chunk_index"] = False
            row["item_id"] = float(row["item_id"])
            injected["triggered"] = True
            assert index_matches_note_snapshot(expected, snap_result) is False
        return snap_result

    monkeypatch.setattr(store, "get_note_index_snapshot", _inject_wrong_type)
    res_chunk_meta = syncer.refresh_note_bundles()
    assert injected["triggered"] is True
    assert res_chunk_meta["indexed"] == 1
    assert index_matches_note_snapshot(expected, real_snapshot("TYPE_N"))
    final = syncer.refresh_note_bundles()
    assert final["index_skipped"] == 1 and final["indexed"] == 0


def test_real_store_acceptance_nonfirst_partial_chroma_missing_fts_rebuild(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_MAX_CHARS", 80)
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_OVERLAP_CHARS", 10)
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    html = (
        "<p>First paragraph long enough to split with uniquealpha wording.</p>"
        "<p>Second paragraph long enough to split with uniquebeta wording.</p>"
        "<p>Third paragraph long enough to split with uniquegamma wording.</p>"
    )
    _add_note(sqlite_path, 10, "ACCEPT_N", "Accept Note", html)
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, _, chunks, _, expected = _expected_note(
        syncer, "ACCEPT_N", max_chars=80, overlap_chars=10
    )
    assert len(chunks) >= 3
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("ACCEPT_N"))
    assert syncer.refresh_note_bundles()["index_skipped"] == 1

    # (a) corrupt a non-first row (::1) Chroma document text.
    assert store.update_chunk_text_preserve_vector("ACCEPT_N::1", "corrupted non-first text")
    snap_a = store.get_note_index_snapshot("ACCEPT_N")
    assert index_matches_note_snapshot(expected, snap_a) is False
    res_a = syncer.refresh_note_bundles()
    assert res_a["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("ACCEPT_N"))
    assert syncer.refresh_note_bundles()["index_skipped"] == 1

    # (b) delete one Chroma row only (partial Chroma; FTS rows intact).
    store._collection.delete(ids=["ACCEPT_N::1"])
    snap_b = store.get_note_index_snapshot("ACCEPT_N")
    assert len(snap_b["chroma_rows"]) == len(chunks) - 1
    assert len(snap_b["chunk_meta_rows"]) == len(chunks)
    assert len(snap_b["fts_rows"]) == len(chunks)
    assert index_matches_note_snapshot(expected, snap_b) is False
    res_b = syncer.refresh_note_bundles()
    assert res_b["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("ACCEPT_N"))
    assert syncer.refresh_note_bundles()["index_skipped"] == 1

    # (c) delete one chunks_fts row (missing FTS row).
    with _open_fts_db(store.fts_path) as conn:
        conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", ("ACCEPT_N::1",))
        conn.commit()
    snap_c = store.get_note_index_snapshot("ACCEPT_N")
    assert len(snap_c["fts_rows"]) == len(chunks) - 1
    assert len(snap_c["chroma_rows"]) == len(chunks)
    assert len(snap_c["chunk_meta_rows"]) == len(chunks)
    assert index_matches_note_snapshot(expected, snap_c) is False
    res_c = syncer.refresh_note_bundles()
    assert res_c["indexed"] == 1
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("ACCEPT_N"))
    calls_after = embedder.calls
    final = syncer.refresh_note_bundles()
    assert final["index_skipped"] == 1
    assert final["indexed"] == 0
    assert embedder.calls == calls_after


def test_snapshot_read_error_fails_closed_without_delete(tmp_path: Path):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "SNAP_ERR", "Snapshot Error", "<p>Body.</p>")
    note = syncer.db.get_note_by_key("SNAP_ERR")
    materialize_note_bundle(note, syncer)
    sentinel = {
        "chroma_rows": [{"id": "SNAP_ERR::0", "text_sha256": "old", "metadata": {"x": 1}}],
        "chunk_meta_rows": {"SNAP_ERR::0": {"chunk_id": "SNAP_ERR::0"}},
        "fts_rows": [("SNAP_ERR::0", "SNAP_ERR", "old")],
    }
    store.rows["SNAP_ERR"] = sentinel
    store.fail_snapshot_for.add("SNAP_ERR")

    res = syncer.refresh_note_bundles()
    assert res["index_errored"] == 1
    assert res["indexed"] == 0
    assert store.rows["SNAP_ERR"] == sentinel
    assert store.delete_calls == []
    assert store.ingest_calls == []


def test_embedding_failure_preserves_old_note_rows_and_retries(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "EMB_N", "Embed Note", "<p>First alphaunique phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    old_snapshot = copy.deepcopy(store.get_note_index_snapshot("EMB_N"))
    assert _keyword_hits(store, "alphaunique", "EMB_N")

    _add_note(sqlite_path, 10, "EMB_N", "Embed Note", "<p>Second betaword phrase.</p>")
    embedder.fail_next = True
    res = syncer.refresh_note_bundles()
    assert res["refreshed"] == 1
    assert res["index_errored"] == 1
    assert res["indexed"] == 0
    assert store.get_note_index_snapshot("EMB_N") == old_snapshot
    assert _keyword_hits(store, "alphaunique", "EMB_N")
    assert not _keyword_hits(store, "betaword", "EMB_N")

    retry = syncer.refresh_note_bundles()
    assert retry["skipped"] == 1  # bundle already current
    assert retry["indexed"] == 1
    _, _, _, _, expected_new = _expected_note(syncer, "EMB_N")
    assert index_matches_note_snapshot(expected_new, store.get_note_index_snapshot("EMB_N"))
    assert _keyword_hits(store, "betaword", "EMB_N")
    assert not _keyword_hits(store, "alphaunique", "EMB_N")


def test_partial_delete_and_ingest_failure_retry_converges_including_revert(
    tmp_path: Path, monkeypatch
):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "RETRY_N", "Retry Note", "<p>Version one alpha.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, _, _, _, expected_v1 = _expected_note(syncer, "RETRY_N")

    original_writer = store._write_document_chunks
    faults = {"remaining": 1}

    def _flaky_writer(*args, **kwargs):
        if faults["remaining"] > 0:
            faults["remaining"] -= 1
            raise RuntimeError("simulated post-embed write fault")
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(store, "_write_document_chunks", _flaky_writer)

    # Edit to v2; post-embed write fails after old rows are deleted.
    _add_note(sqlite_path, 10, "RETRY_N", "Retry Note", "<p>Version two beta.</p>")
    res = syncer.refresh_note_bundles()
    assert res["index_errored"] == 1
    snap_partial = store.get_note_index_snapshot("RETRY_N")
    assert index_matches_note_snapshot(expected_v1, snap_partial) is False
    _, _, _, _, expected_v2 = _expected_note(syncer, "RETRY_N")
    assert index_matches_note_snapshot(expected_v2, snap_partial) is False

    # Retry while still v2 converges.
    retry = syncer.refresh_note_bundles()
    assert retry["indexed"] == 1
    assert index_matches_note_snapshot(expected_v2, store.get_note_index_snapshot("RETRY_N"))

    # Fault again on v3, then revert to v2 before retry; retry converges to live v2.
    faults["remaining"] = 1
    _add_note(sqlite_path, 10, "RETRY_N", "Retry Note", "<p>Version three gamma.</p>")
    assert syncer.refresh_note_bundles()["index_errored"] == 1
    _add_note(sqlite_path, 10, "RETRY_N", "Retry Note", "<p>Version two beta.</p>")
    revert_retry = syncer.refresh_note_bundles()
    assert revert_retry["indexed"] == 1
    assert index_matches_note_snapshot(expected_v2, store.get_note_index_snapshot("RETRY_N"))
    assert _keyword_hits(store, "beta", "RETRY_N")
    assert not _keyword_hits(store, "gamma", "RETRY_N")


def test_bundle_document_bytes_mismatch_rematerializes_and_indexes_exact_bundle(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "BYTES_N", "Bytes Note", "<p>Canonical phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, parts, _, _, expected = _expected_note(syncer, "BYTES_N")
    doc_path = cache_dir / "BYTES_N" / "document.md"
    # Metadata stays current but raw bytes are corrupted and index rows are missing.
    doc_path.write_bytes(b"corrupted non-canonical bytes\n")
    store.delete_document("BYTES_N")

    res = syncer.refresh_note_bundles()
    assert res["refreshed"] == 1
    assert res["indexed"] == 1
    assert doc_path.read_bytes() == parts.full_doc.encode("utf-8")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("BYTES_N"))
    assert _keyword_hits(store, "Canonical", "BYTES_N")


def test_bundle_materialization_failure_aborts_direct_and_sweep_index_preserving_old_rows(
    tmp_path: Path, monkeypatch
):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "FAIL_DIR", "Fail Direct", "<p>Old direct body.</p>")
    _add_note(sqlite_path, 11, "FAIL_SWP", "Fail Sweep", "<p>Old sweep body.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 2
    old_direct = store.get_note_index_snapshot("FAIL_DIR")
    old_sweep = store.get_note_index_snapshot("FAIL_SWP")

    _add_note(sqlite_path, 10, "FAIL_DIR", "Fail Direct", "<p>New direct body.</p>")
    _add_note(sqlite_path, 11, "FAIL_SWP", "Fail Sweep", "<p>New sweep body.</p>")

    def _fail_materialize(*args, **kwargs):
        raise RuntimeError("materialize failure")

    monkeypatch.setattr("zocrates.rag.library_syncer.materialize_note_bundle", _fail_materialize)
    sweep = syncer.refresh_note_bundles()
    assert sweep["errored"] == 2
    assert sweep["index_errored"] == 0
    assert store.get_note_index_snapshot("FAIL_DIR") == old_direct
    assert store.get_note_index_snapshot("FAIL_SWP") == old_sweep

    live_direct = syncer.db.get_note_by_key("FAIL_DIR")
    with pytest.raises(RuntimeError, match="materialize failure"):
        asyncio.run(syncer._ingest_standalone_note(live_direct))
    assert store.get_note_index_snapshot("FAIL_DIR") == old_direct


def test_purge_serializes_with_sweep_and_direct_reindex(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "RACE_SWP", "Race Sweep", "<p>Race sweep body.</p>")
    _add_note(sqlite_path, 11, "RACE_DIR", "Race Direct", "<p>Race direct body.</p>")
    note_a = syncer.db.get_note_by_key("RACE_SWP")
    note_b = syncer.db.get_note_by_key("RACE_DIR")
    for note in (note_a, note_b):
        materialize_note_bundle(note, syncer)
        parts = compose_note_bundle_document(note)
        chunks = chunk_note_bundle_document(parts.full_doc, document_title=parts.title)
        store.seed_note_rows(note, chunks)
    store.ingest_calls.clear()
    _mark_deleted(sqlite_path, 10)
    _mark_deleted(sqlite_path, 11)

    trackers: dict[str, _TrackingRLock] = {}

    def _tracked_lock(item_key: str) -> _TrackingRLock:
        return trackers.setdefault(item_key, _TrackingRLock())

    monkeypatch.setattr(syncer, "_note_lock", _tracked_lock)

    original_delete_cached = syncer.processor.delete_cached
    purge_entered = {"RACE_SWP": threading.Event(), "RACE_DIR": threading.Event()}
    purge_release = {"RACE_SWP": threading.Event(), "RACE_DIR": threading.Event()}
    purge_done = {"RACE_SWP": threading.Event(), "RACE_DIR": threading.Event()}

    def _blocking_delete_cached(item_key, update_root_index=True):
        if item_key in purge_entered:
            purge_entered[item_key].set()
            assert purge_release[item_key].wait(5)
        result = original_delete_cached(item_key, update_root_index=update_root_index)
        if item_key in purge_done:
            purge_done[item_key].set()
        return result

    monkeypatch.setattr(syncer.processor, "delete_cached", _blocking_delete_cached)

    # Pre-fetched sweep list includes RACE_SWP even though DB deletion happened
    # before the loop; inside the per-note lock revalidation must skip it.
    monkeypatch.setattr(syncer.db, "get_all_notes", lambda: [note_a])

    tracker_a = _tracked_lock("RACE_SWP")
    purge_ids: dict[str, int] = {}
    sweep_results: dict[str, dict] = {}
    sweep_done_a = threading.Event()
    sweep_ids: dict[str, int] = {}

    def _run_purge(item_key: str, label: str) -> None:
        purge_ids[label] = threading.get_ident()
        syncer.purge_item(item_key, regenerate_index=False)

    def _run_sweep() -> None:
        sweep_ids["sweep"] = threading.get_ident()
        sweep_results["res"] = syncer.refresh_note_bundles()
        sweep_done_a.set()

    purge_thread_a = threading.Thread(target=_run_purge, args=("RACE_SWP", "a"))
    purge_thread_a.start()
    assert purge_entered["RACE_SWP"].wait(5)
    # Purge holds the per-note lock while blocked inside delete_cached.
    assert tracker_a.acquired.is_set()
    assert tracker_a.owners == [purge_ids["a"]]

    tracker_a.reset_signals()
    sweep_thread = threading.Thread(target=_run_sweep)
    sweep_thread.start()
    assert tracker_a.acquire_attempted.wait(5)
    # Helper attempted the lock and is blocked until purge releases it.
    assert not tracker_a.acquired.is_set()
    assert not sweep_done_a.is_set()
    assert tracker_a.owners == [purge_ids["a"]]

    purge_release["RACE_SWP"].set()
    purge_thread_a.join(5)
    sweep_thread.join(5)
    assert purge_done["RACE_SWP"].is_set()
    assert sweep_done_a.is_set()
    assert not purge_thread_a.is_alive()
    assert not sweep_thread.is_alive()
    assert tracker_a.owners == [purge_ids["a"], sweep_ids["sweep"]]
    assert "RACE_SWP" not in store.rows
    assert not (cache_dir / "RACE_SWP").exists()
    assert not any(call[0] == "RACE_SWP" for call in store.ingest_calls)
    assert sweep_results["res"]["indexed"] == 0

    # Direct reindex racing purge on another note must also skip after purge.
    tracker_b = _tracked_lock("RACE_DIR")
    direct_results: dict[str, str] = {}
    direct_ids: dict[str, int] = {}

    def _run_direct() -> None:
        direct_ids["direct"] = threading.get_ident()
        direct_results["res"] = syncer._sync_note_index(note_b, force=True)

    purge_thread_b = threading.Thread(target=_run_purge, args=("RACE_DIR", "b"))
    purge_thread_b.start()
    assert purge_entered["RACE_DIR"].wait(5)
    assert tracker_b.acquired.is_set()
    assert tracker_b.owners == [purge_ids["b"]]

    tracker_b.reset_signals()
    direct_thread = threading.Thread(target=_run_direct)
    direct_thread.start()
    assert tracker_b.acquire_attempted.wait(5)
    assert not tracker_b.acquired.is_set()
    assert "res" not in direct_results
    assert tracker_b.owners == [purge_ids["b"]]

    purge_release["RACE_DIR"].set()
    purge_thread_b.join(5)
    direct_thread.join(5)
    assert purge_done["RACE_DIR"].is_set()
    assert not purge_thread_b.is_alive()
    assert not direct_thread.is_alive()
    assert tracker_b.owners == [purge_ids["b"], direct_ids["direct"]]
    assert direct_results["res"] == "skipped"
    assert "RACE_DIR" not in store.rows
    assert not (cache_dir / "RACE_DIR").exists()
    assert not any(call[0] == "RACE_DIR" for call in store.ingest_calls)


def test_purge_waits_for_in_flight_helper_and_then_removes_rows(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "HELP_RACE", "Helper Race", "<p>Helper race body.</p>")
    note = syncer.db.get_note_by_key("HELP_RACE")

    tracker = _TrackingRLock()
    monkeypatch.setattr(syncer, "_note_lock", lambda item_key: tracker)

    original_ingest = store.ingest_note_document
    helper_inside_ingest = threading.Event()
    release_helper = threading.Event()

    def _blocking_ingest(item_key, item_id, chunks, extra_metadata=None):
        helper_inside_ingest.set()
        assert release_helper.wait(5)
        return original_ingest(item_key, item_id, chunks, extra_metadata)

    monkeypatch.setattr(store, "ingest_note_document", _blocking_ingest)

    helper_ids: dict[str, int] = {}
    helper_results: dict[str, str] = {}
    helper_done = threading.Event()

    def _run_helper() -> None:
        helper_ids["helper"] = threading.get_ident()
        helper_results["res"] = syncer._sync_note_index(note, force=True)
        helper_done.set()

    helper_thread = threading.Thread(target=_run_helper)
    helper_thread.start()
    assert helper_inside_ingest.wait(5)
    # Helper holds the per-note lock across the blocking ingest.
    assert tracker.acquired.is_set()
    assert tracker.owners == [helper_ids["helper"]]
    assert not helper_done.is_set()

    tracker.reset_signals()
    purge_ids: dict[str, int] = {}
    purge_done = threading.Event()

    def _run_purge() -> None:
        purge_ids["purge"] = threading.get_ident()
        syncer.purge_item("HELP_RACE", regenerate_index=False)
        purge_done.set()

    purge_thread = threading.Thread(target=_run_purge)
    purge_thread.start()
    assert tracker.acquire_attempted.wait(5)
    # Purge blocked on the helper's lock and cannot complete before release.
    assert not tracker.acquired.is_set()
    assert not purge_done.is_set()
    assert tracker.owners == [helper_ids["helper"]]

    release_helper.set()
    helper_thread.join(5)
    purge_thread.join(5)
    assert helper_done.is_set()
    assert purge_done.is_set()
    assert not helper_thread.is_alive()
    assert not purge_thread.is_alive()
    assert helper_results["res"] == "processed"
    assert tracker.owners == [helper_ids["helper"], purge_ids["purge"]]
    assert any(call[0] == "HELP_RACE" for call in store.ingest_calls)
    assert "HELP_RACE" in store.delete_calls
    assert "HELP_RACE" not in store.rows
    assert not (cache_dir / "HELP_RACE").exists()


def test_double_active_revalidation_interruption_converges_next_sweep(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_parent(sqlite_path, 1, "PARENT_LIVE")
    _add_note(sqlite_path, 10, "DOUBLE_N", "Double Note", "<p>Double active body.</p>", parent_item_id=1)
    note = syncer.db.get_note_by_key("DOUBLE_N")

    original_get = syncer.db.get_note_by_key

    def _get_then_trash_parent(note_key):
        fetched = original_get(note_key)
        if fetched is not None:
            _mark_deleted(sqlite_path, 1)
        return fetched

    monkeypatch.setattr(syncer.db, "get_note_by_key", _get_then_trash_parent)
    result = syncer._sync_note_index(note)
    assert result == "skipped"
    assert store.ingest_calls == []
    assert not (cache_dir / "DOUBLE_N" / "document.md").exists()

    monkeypatch.undo()
    _remove_deleted(sqlite_path, 1)
    res = syncer.refresh_note_bundles()
    assert res["indexed"] == 1
    assert "DOUBLE_N" in store.rows


def test_concurrent_sweep_direct_stale_writer_prevented(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "CONC_N", "Concurrent Note", "<p>Version one stale phrase.</p>")
    stale_note = syncer.db.get_note_by_key("CONC_N")

    original_ingest = store.ingest_note_document
    first_entered = threading.Event()
    release_first = threading.Event()
    recorded_texts: list[list[str]] = []

    def _blocking_ingest(item_key, item_id, chunks, extra_metadata=None):
        recorded_texts.append([chunk.text for chunk in chunks])
        if len(recorded_texts) == 1:
            first_entered.set()
            assert release_first.wait(5)
        return original_ingest(item_key, item_id, chunks, extra_metadata)

    monkeypatch.setattr(store, "ingest_note_document", _blocking_ingest)
    results: dict[str, str] = {}
    t1 = threading.Thread(
        target=lambda: results.setdefault("t1", syncer._sync_note_index(stale_note, force=True))
    )
    t1.start()
    assert first_entered.wait(5)

    # Live note changes while T1 holds the per-note lock.
    _add_note(sqlite_path, 10, "CONC_N", "Concurrent Note", "<p>Version two fresh phrase.</p>")
    t2 = threading.Thread(
        target=lambda: results.setdefault("t2", syncer._sync_note_index(stale_note, force=True))
    )
    t2.start()
    time.sleep(0.1)
    release_first.set()
    t1.join(5)
    t2.join(5)

    assert results["t1"] == "processed"
    assert results["t2"] == "processed"
    assert len(recorded_texts) == 2
    assert any("Version one stale phrase" in text for text in recorded_texts[0])
    assert any("Version two fresh phrase" in text for text in recorded_texts[1])
    _, _, _, _, expected_v2 = _expected_note(syncer, "CONC_N")
    assert index_matches_note_snapshot(expected_v2, store.get_note_index_snapshot("CONC_N"))


@pytest.mark.asyncio
async def test_sync_item_and_ingest_items_note_parent_preserved_with_parent_scoped_search(tmp_path: Path):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "PARENT_SEARCH")
    _add_note(
        sqlite_path,
        10,
        "CHILD_SYNC",
        "Child Sync Note",
        "<p>First parentsearch phrase.</p>",
        parent_item_id=1,
    )

    result = await syncer.sync_item("CHILD_SYNC")
    assert result == "processed"
    snap = store.get_note_index_snapshot("CHILD_SYNC")
    meta = snap["chroma_rows"][0]["metadata"]
    assert meta["parent_item_key"] == "PARENT_SEARCH"
    assert meta["is_standalone"] is False
    assert snap["chunk_meta_rows"]["CHILD_SYNC::0"]["parent_item_key"] == "PARENT_SEARCH"
    hits = store.search("parentsearch", item_key_filter=["PARENT_SEARCH"])
    assert any(hit.item_key == "CHILD_SYNC" for hit in hits)

    _add_note(
        sqlite_path,
        10,
        "CHILD_SYNC",
        "Child Sync Note",
        "<p>Second parentsearch updatedphrase.</p>",
        parent_item_id=1,
    )
    summary = await syncer.ingest_items([10])
    assert summary["processed"] == 1
    snap2 = store.get_note_index_snapshot("CHILD_SYNC")
    assert snap2["chroma_rows"][0]["metadata"]["parent_item_key"] == "PARENT_SEARCH"
    assert snap2["chroma_rows"][0]["metadata"]["is_standalone"] is False
    hits2 = store.search("updatedphrase", item_key_filter=["PARENT_SEARCH"])
    assert any(hit.item_key == "CHILD_SYNC" for hit in hits2)


@pytest.mark.asyncio
async def test_sibling_child_failure_isolation(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_parent(sqlite_path, 10, "PARENT_SIB")
    _add_note(sqlite_path, 11, "BADCHILD", "Bad Child", "<p>Bad child body.</p>", parent_item_id=10)
    _add_note(sqlite_path, 12, "GOODCHILD", "Good Child", "<p>Good child body.</p>", parent_item_id=10)
    monkeypatch.setattr(syncer.db, "get_item", lambda item_id: None)
    syncer.db.get_attachments = lambda item_id: []

    original_materialize = materialize_note_bundle

    def _flaky_materialize(note, syncer_arg, cache_dir_arg=None, *, parts=None):
        if note.note_key == "BADCHILD":
            raise RuntimeError("bad sibling materialization failure")
        return original_materialize(note, syncer_arg, cache_dir_arg, parts=parts)

    monkeypatch.setattr("zocrates.rag.library_syncer.materialize_note_bundle", _flaky_materialize)
    result = await syncer._ingest_item(10, "PARENT_SIB", "Parent Sibling")
    assert result == "processed"
    assert "BADCHILD" not in store.rows
    assert "GOODCHILD" in store.rows
    assert store.rows["GOODCHILD"]["chroma_rows"][0]["metadata"]["parent_item_key"] == "PARENT_SIB"


@pytest.mark.asyncio
async def test_note_work_offloaded_to_executor(tmp_path: Path, monkeypatch):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "OFFLOAD_N", "Offload Note", "<p>Offload body.</p>")
    note = syncer.db.get_note_by_key("OFFLOAD_N")
    main_thread_id = threading.get_ident()
    recorded_threads: list[int] = []

    def _record_sync(note_arg, *, force=False, cancel_check=None):
        recorded_threads.append(threading.get_ident())
        return "skipped"

    monkeypatch.setattr(syncer, "_sync_note_index", _record_sync)
    result = await syncer._ingest_standalone_note(note)
    assert result == "skipped"
    assert len(recorded_threads) == 1
    assert recorded_threads[0] != main_thread_id


def test_cancellation_during_initial_note_reindex_leaves_remaining_untouched(tmp_path: Path):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    for idx in (10, 11, 12):
        _add_note(sqlite_path, idx, f"CANCEL_{idx}", f"Cancel {idx}", f"<p>Cancel body {idx}.</p>")

    calls = {"count": 0}

    def cancel_check() -> bool:
        calls["count"] += 1
        # Two polls happen for note 10 (loop top + index reconciliation entry);
        # the third poll stops before note 11.
        return calls["count"] > 2

    reconciled: set[str] = set()
    res = syncer.refresh_note_bundles(
        cancel_check=cancel_check, reconciled_keys_out=reconciled
    )
    assert res["refreshed"] == 1
    assert res["indexed"] == 1
    assert reconciled == {"CANCEL_10"}
    assert "CANCEL_10" in store.rows
    assert "CANCEL_11" not in store.rows
    assert "CANCEL_12" not in store.rows
    assert not (cache_dir / "CANCEL_11" / "document.md").exists()
    assert not (cache_dir / "CANCEL_12" / "document.md").exists()

    resumed: set[str] = set()
    resumed_res = syncer.refresh_note_bundles(reconciled_keys_out=resumed)
    assert resumed_res["refreshed"] == 2
    assert resumed_res["indexed"] == 2
    assert resumed == {"CANCEL_10", "CANCEL_11", "CANCEL_12"}
    assert "CANCEL_10" in store.rows
    assert "CANCEL_11" in store.rows
    assert "CANCEL_12" in store.rows


def test_real_store_note_chunks_line_spans_searchable_and_convergent(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    html = (
        "<h2>Findings</h2><p>First alpha unique phrase.</p>"
        "<h2>Details</h2><p>Second beta unique phrase.</p>"
        "<ul><li>List gamma phrase.</li></ul>"
    )
    _add_note(sqlite_path, 10, "REAL_N", "Real Store Note", html)
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, parts, chunks, extra, expected = _expected_note(syncer, "REAL_N")
    snap = store.get_note_index_snapshot("REAL_N")
    assert index_matches_note_snapshot(expected, snap)
    assert len(chunks) >= 2
    for chunk in chunks:
        cid = f"REAL_N::{chunk.chunk_index}"
        chroma = next(row for row in snap["chroma_rows"] if row["id"] == cid)
        assert chroma["metadata"]["line_start"] == chunk.line_start
        assert chroma["metadata"]["line_end"] == chunk.line_end
        assert snap["chunk_meta_rows"][cid]["line_start"] == chunk.line_start
        assert snap["chunk_meta_rows"][cid]["line_end"] == chunk.line_end
        assert path_in_bundle(parts.full_doc, chunk.source_char_start, chunk.source_char_end, chunk.text)

    assert _keyword_hits(store, "betaphrease", "REAL_N") or _keyword_hits(store, "beta", "REAL_N")
    hits = store.search("beta", item_key_filter=["REAL_N"])
    assert hits
    beta_chunk = next(c for c in chunks if "Second beta unique phrase." in c.text)
    assert any(
        hit.line_start == beta_chunk.line_start and hit.line_end == beta_chunk.line_end
        for hit in hits
    )

    _add_note(sqlite_path, 10, "REAL_N", "Real Store Note", "<p>Updated delta sentence.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    assert _keyword_hits(store, "delta", "REAL_N")
    assert not _keyword_hits(store, "gamma", "REAL_N")
    calls_after = embedder.calls
    second = syncer.refresh_note_bundles()
    assert second["index_skipped"] == 1 and second["indexed"] == 0
    assert embedder.calls == calls_after


def path_in_bundle(full_doc: str, start: int, end: int, text: str) -> bool:
    return full_doc[start:end] == text


def test_hr_body_note_indexed_as_text_and_retrievable(tmp_path: Path):
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(
        sqlite_path, 10, "HR_NOTE", "HR Note", "<hr/><p>uniquehrbody phrase</p><hr/>"
    )
    res = syncer.refresh_note_bundles()
    assert res["indexed"] == 1
    _, _, chunks, _, expected = _expected_note(syncer, "HR_NOTE")
    assert len(chunks) == 1
    assert chunks[0].chunk_type == "text"
    assert "---" in chunks[0].text and "uniquehrbody" in chunks[0].text
    snap = store.get_note_index_snapshot("HR_NOTE")
    assert index_matches_note_snapshot(expected, snap)
    assert all(row["metadata"]["chunk_type"] == "text" for row in snap["chroma_rows"])
    assert all(row["chunk_type"] == "text" for row in snap["chunk_meta_rows"].values())
    assert _keyword_hits(store, "uniquehrbody", "HR_NOTE")
    hits = store.search("uniquehrbody", item_key_filter=["HR_NOTE"])
    assert hits and any(hit.chunk_type == "text" for hit in hits)


def test_real_store_overlapping_note_chunks_intersecting_ids(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_MAX_CHARS", 45)
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_OVERLAP_CHARS", 21)
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(
        sqlite_path,
        10,
        "OVER_N",
        "Overlap Note",
        "<p>Alpha paragraph value.</p>"
        "<p>Beta paragraph value.</p>"
        "<p>Gamma paragraph value.</p>",
    )
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, parts, chunks, _, expected = _expected_note(
        syncer, "OVER_N", max_chars=45, overlap_chars=21
    )
    assert len(chunks) == 2
    assert chunks[0].source_char_end - chunks[1].source_char_start == 21
    assert (
        parts.full_doc[chunks[1].source_char_start : chunks[0].source_char_end]
        == "Beta paragraph value."
    )
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("OVER_N"))
    beta_pos = parts.full_doc.index("Beta paragraph value.")
    beta_line = parts.full_doc.count("\n", 0, beta_pos) + 1
    assert store.get_intersecting_chunk_ids("OVER_N", beta_line, beta_line) == [
        "OVER_N::0",
        "OVER_N::1",
    ]


def test_real_store_second_sweep_zero_embeddings_with_contiguous_indices(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_MAX_CHARS", 80)
    monkeypatch.setattr("zocrates.rag.library_syncer.CHUNK_OVERLAP_CHARS", 10)
    syncer, embedder, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    body = "<p>First paragraph long enough to split with uniquealpha wording.</p>" \
           "<p>Second paragraph long enough to split with uniquebeta wording.</p>" \
           "<p>Third paragraph long enough to split with uniquegamma wording.</p>"
    _add_note(sqlite_path, 10, "IDX_REAL", "Index Real", body)
    first = syncer.refresh_note_bundles()
    assert first["indexed"] == 1
    assert embedder.calls == 1
    assert embedder.embedded_texts > 1
    snap = store.get_note_index_snapshot("IDX_REAL")
    indices = sorted(row["chunk_index"] for row in snap["chunk_meta_rows"].values())
    assert indices == list(range(len(indices)))
    assert indices == list(range(embedder.embedded_texts))
    ids = {row["id"] for row in snap["chroma_rows"]}
    assert ids == {f"IDX_REAL::{i}" for i in range(len(indices))}
    chroma_pairs = sorted(
        (row["id"], row["metadata"]["chunk_index"]) for row in snap["chroma_rows"]
    )
    expected_pairs = sorted((f"IDX_REAL::{i}", i) for i in range(len(indices)))
    assert chroma_pairs == expected_pairs
    for row in snap["chroma_rows"]:
        suffix_index = int(row["id"].split("::", 1)[1])
        assert row["metadata"]["chunk_index"] == suffix_index
    calls_before = embedder.calls
    texts_before = embedder.embedded_texts
    second = syncer.refresh_note_bundles()
    assert second["index_skipped"] == 1
    assert second["indexed"] == 0
    assert embedder.calls == calls_before
    assert embedder.embedded_texts == texts_before


def test_crlf_raw_byte_document_mismatch_rematerialized(tmp_path: Path):
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path)
    _add_note(sqlite_path, 10, "CRLF_N", "CRLF Note", "<p>Line one.</p><p>Line two.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _, parts, _, _, expected = _expected_note(syncer, "CRLF_N")
    doc_path = cache_dir / "CRLF_N" / "document.md"
    canonical_bytes = parts.full_doc.encode("utf-8")
    assert doc_path.read_bytes() == canonical_bytes
    assert b"\r\n" not in canonical_bytes

    crlf_bytes = canonical_bytes.replace(b"\n", b"\r\n")
    doc_path.write_bytes(crlf_bytes)
    assert doc_path.read_bytes() != canonical_bytes

    res = syncer.refresh_note_bundles()
    assert res["refreshed"] == 1
    assert res["skipped"] == 0
    assert doc_path.read_bytes() == canonical_bytes
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("CRLF_N"))


def _install_note_compose_counters(syncer: LibrarySyncer, monkeypatch):
    """Count live revalidations, canonical compositions, and materializations."""
    counts = {
        "revalidate": 0,
        "syncer_compose": 0,
        "doc_compose": 0,
        "materialize": 0,
    }
    materialize_parts: list[object] = []

    import zocrates.rag.document_processor as doc_proc
    import zocrates.rag.library_syncer as lib_sync

    original_revalidate = syncer._revalidate_live_note

    def _count_revalidate(note_key):
        counts["revalidate"] += 1
        return original_revalidate(note_key)

    monkeypatch.setattr(syncer, "_revalidate_live_note", _count_revalidate)

    original_syncer_compose = lib_sync.compose_note_bundle_document
    original_doc_compose = doc_proc.compose_note_bundle_document

    def _count_syncer_compose(note, **kwargs):
        counts["syncer_compose"] += 1
        return original_syncer_compose(note, **kwargs)

    def _count_doc_compose(note, **kwargs):
        counts["doc_compose"] += 1
        return original_doc_compose(note, **kwargs)

    monkeypatch.setattr(
        "zocrates.rag.library_syncer.compose_note_bundle_document",
        _count_syncer_compose,
    )
    monkeypatch.setattr(
        "zocrates.rag.document_processor.compose_note_bundle_document",
        _count_doc_compose,
    )

    original_materialize = lib_sync.materialize_note_bundle

    def _count_materialize(note, syncer_arg, cache_dir_arg=None, *, parts=None):
        counts["materialize"] += 1
        materialize_parts.append(parts)
        return original_materialize(note, syncer_arg, cache_dir_arg, parts=parts)

    monkeypatch.setattr(
        "zocrates.rag.library_syncer.materialize_note_bundle", _count_materialize
    )
    return counts, materialize_parts


def test_refresh_note_bundles_revalidates_and_composes_once_per_note(
    tmp_path: Path, monkeypatch
):
    """Sweep revalidates and composes each note once, passing parts to materialize."""
    from zocrates.rag.document_processor import NoteBundleParts

    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "ONCE_N", "Once Note", "<p>Single composition phrase.</p>")
    counts, materialize_parts = _install_note_compose_counters(syncer, monkeypatch)

    first = syncer.refresh_note_bundles()
    assert first["refreshed"] == 1
    assert first["indexed"] == 1
    assert counts == {
        "revalidate": 1,
        "syncer_compose": 1,
        "doc_compose": 0,
        "materialize": 1,
    }
    assert len(materialize_parts) == 1
    assert isinstance(materialize_parts[0], NoteBundleParts)
    assert "Single composition phrase." in materialize_parts[0].full_doc

    second = syncer.refresh_note_bundles()
    assert second["skipped"] == 1
    assert second["refreshed"] == 0
    assert second["index_skipped"] == 1
    assert second["indexed"] == 0
    assert counts == {
        "revalidate": 2,
        "syncer_compose": 2,
        "doc_compose": 0,
        "materialize": 1,
    }
    assert len(materialize_parts) == 1


def test_sync_note_index_composes_and_materializes_once_without_internal_recompose(
    tmp_path: Path, monkeypatch
):
    """Direct _sync_note_index composes/materializes once per call and preserves semantics."""
    from zocrates.rag.document_processor import NoteBundleParts

    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "DIRECT_N", "Direct Note", "<p>Direct body phrase.</p>")
    note = syncer.db.get_note_by_key("DIRECT_N")
    counts, materialize_parts = _install_note_compose_counters(syncer, monkeypatch)

    assert syncer._sync_note_index(note) == "processed"
    assert counts == {
        "revalidate": 1,
        "syncer_compose": 1,
        "doc_compose": 0,
        "materialize": 1,
    }
    assert isinstance(materialize_parts[0], NoteBundleParts)

    assert syncer._sync_note_index(note) == "skipped"
    assert counts == {
        "revalidate": 2,
        "syncer_compose": 2,
        "doc_compose": 0,
        "materialize": 2,
    }
    assert len(materialize_parts) == 2


def _disable_graph_relations(monkeypatch):
    def _graph_disabled(*args, **kwargs):
        return {"enabled": False}

    monkeypatch.setattr("zocrates.config.get_graph_relations_config", _graph_disabled)
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.get_graph_relations_config", _graph_disabled
    )


@pytest.mark.asyncio
async def test_full_sync_reconciles_standalone_note_once_via_refresh_sweep(
    tmp_path: Path, monkeypatch
):
    """full_sync reconciles standalone notes in the refresh sweep and skips a second pass."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "FULL_NOTE", "Full Sync Note", "<p>Full sync body phrase.</p>")

    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    _disable_graph_relations(monkeypatch)

    refresh_results: list[dict] = []
    refresh_reconciled: list[set[str] | None] = []
    original_refresh = syncer.refresh_note_bundles

    def _record_refresh(
        cancel_check=None, *, reconciled_keys_out=None, changed_keys_out=None
    ):
        result = original_refresh(
            cancel_check=cancel_check,
            reconciled_keys_out=reconciled_keys_out,
            changed_keys_out=changed_keys_out,
        )
        refresh_results.append(result)
        refresh_reconciled.append(
            set(reconciled_keys_out) if reconciled_keys_out is not None else None
        )
        return result

    monkeypatch.setattr(syncer, "refresh_note_bundles", _record_refresh)

    standalone_calls: list[str] = []
    original_standalone = syncer._ingest_standalone_note

    async def _spy_standalone(
        note, force=False, *, evaluate_edges=True, changed_keys_out=None
    ):
        standalone_calls.append(note.note_key)
        return await original_standalone(
            note,
            force=force,
            evaluate_edges=evaluate_edges,
            changed_keys_out=changed_keys_out,
        )

    monkeypatch.setattr(syncer, "_ingest_standalone_note", _spy_standalone)

    first = await syncer.full_sync()
    assert first["processed"] == 0
    assert first["skipped"] == 1
    assert first["errors"] == 0
    assert standalone_calls == []
    assert len(refresh_results) == 1
    assert refresh_results[0]["refreshed"] == 1
    assert refresh_results[0]["indexed"] == 1
    assert refresh_reconciled[0] == {"FULL_NOTE"}
    assert (cache_dir / "FULL_NOTE" / "document.md").exists()
    assert [call[0] for call in store.ingest_calls] == ["FULL_NOTE"]

    second = await syncer.full_sync()
    assert second["processed"] == 0
    assert second["skipped"] == 1
    assert second["errors"] == 0
    assert standalone_calls == []
    assert len(refresh_results) == 2
    assert refresh_results[1]["refreshed"] == 0
    assert refresh_results[1]["skipped"] == 1
    assert refresh_results[1]["indexed"] == 0
    assert refresh_results[1]["index_skipped"] == 1
    assert refresh_reconciled[1] == {"FULL_NOTE"}
    assert len(store.ingest_calls) == 1


def test_refresh_note_bundles_cancelled_index_entry_is_not_recorded(tmp_path: Path):
    """Cancellation at index-reconciliation entry skips indexing and out-set recording."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "CANCEL_ENTRY_N", "Cancel Entry", "<p>Entry body.</p>")

    calls = {"count": 0}

    def cancel_check() -> bool:
        calls["count"] += 1
        # False at loop top, True at index-reconciliation entry.
        return calls["count"] >= 2

    reconciled: set[str] = set()
    res = syncer.refresh_note_bundles(
        cancel_check=cancel_check, reconciled_keys_out=reconciled
    )
    assert res["refreshed"] == 1
    assert res["index_skipped"] == 1
    assert res["indexed"] == 0
    assert reconciled == set()
    assert "CANCEL_ENTRY_N" not in store.rows


def test_refresh_note_bundles_reconciled_out_tracks_only_successful_notes(
    tmp_path: Path, monkeypatch
):
    """Out set includes processed/cleared/snapshot-match notes only, not failures/inactive."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "GOOD_N", "Good Note", "<p>Good note body.</p>")
    _add_note(sqlite_path, 11, "EMPTY_N", "Empty Note", "<p>Initial empty body.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 2
    store.ingest_calls.clear()
    _add_note(sqlite_path, 11, "EMPTY_N", "Empty Note", "<p></p>")
    _add_note(sqlite_path, 12, "BAD_IDX_N", "Bad Index Note", "<p>Bad index body.</p>")
    _add_note(sqlite_path, 13, "INACTIVE_N", "Inactive Note", "<p>Inactive body.</p>")
    store.fail_ingest_for.add("BAD_IDX_N")

    original_get_note = syncer.db.get_note_by_key

    def _get_note(note_key):
        if note_key == "INACTIVE_N":
            return None
        return original_get_note(note_key)

    monkeypatch.setattr(syncer.db, "get_note_by_key", _get_note)

    reconciled: set[str] = set()
    res = syncer.refresh_note_bundles(reconciled_keys_out=reconciled)
    assert res["indexed"] == 0
    assert res["cleared"] == 1
    assert res["index_errored"] == 1
    assert reconciled == {"GOOD_N", "EMPTY_N"}


def test_refresh_note_bundles_changed_out_tracks_only_raw_processed(tmp_path: Path):
    """Changed-key out set records raw processed notes only; cleared/skipped/errors excluded."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "SKIP_N", "Skip Note", "<p>Stable skip phrase.</p>")
    _add_note(sqlite_path, 11, "CLEAR_N", "Clear Note", "<p>Will be cleared phrase.</p>")
    _add_note(sqlite_path, 12, "BAD_N", "Bad Note", "<p>Bad index phrase.</p>")
    store.fail_ingest_for.add("BAD_N")

    changed: set[str] = set()
    res = syncer.refresh_note_bundles(changed_keys_out=changed)
    assert res["indexed"] == 2
    assert res["index_errored"] == 1
    assert changed == {"SKIP_N", "CLEAR_N"}

    # Second sweep: SKIP_N skipped, CLEAR_N raw cleared, EMPTY_N initially empty raw skipped.
    _add_note(sqlite_path, 11, "CLEAR_N", "Clear Note", "<p></p>")
    _add_note(sqlite_path, 13, "EMPTY_N", "Empty Note", "<p></p>")
    changed2: set[str] = set()
    res2 = syncer.refresh_note_bundles(changed_keys_out=changed2)
    assert res2["cleared"] == 1
    assert res2["index_errored"] == 1
    assert changed2 == set()

    # Bundle-repaired empty note with a title change still snapshot-skips; not recorded.
    _add_note(sqlite_path, 13, "EMPTY_N", "Renamed Empty Note", "<p></p>")
    changed3: set[str] = set()
    res3 = syncer.refresh_note_bundles(changed_keys_out=changed3)
    assert res3["index_skipped"] >= 1
    assert changed3 == set()


def test_refresh_note_bundles_changed_out_records_non_empty_title_reparent(
    tmp_path: Path,
):
    """A non-empty note whose title/parent changed returns raw processed and is recorded."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_parent(sqlite_path, 1, "P1", "Parent One")
    _add_parent(sqlite_path, 2, "P2", "Parent Two")
    _add_note(
        sqlite_path,
        10,
        "CHILD_NOTE",
        "Child Note",
        "<p>Child note phrase.</p>",
        parent_item_id=1,
    )
    assert syncer.refresh_note_bundles()["indexed"] == 1

    _add_note(
        sqlite_path,
        10,
        "CHILD_NOTE",
        "Renamed Child Note",
        "<p>Child note phrase.</p>",
        parent_item_id=2,
    )
    changed: set[str] = set()
    res = syncer.refresh_note_bundles(changed_keys_out=changed)
    assert res["indexed"] == 1
    assert changed == {"CHILD_NOTE"}


@pytest.mark.asyncio
async def test_full_sync_cancellation_during_note_sweep_leaves_later_notes_untouched(
    tmp_path: Path, monkeypatch
):
    """full_sync cancellation during note sweep keeps only reconciled notes and later ones untouched."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "CANCEL_A", "Cancel A", "<p>First cancel body.</p>")
    _add_note(sqlite_path, 11, "CANCEL_B", "Cancel B", "<p>Second cancel body.</p>")

    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    _disable_graph_relations(monkeypatch)

    reconciled_sweeps: list[set[str] | None] = []
    original_refresh = syncer.refresh_note_bundles

    def _record_refresh(
        cancel_check=None, *, reconciled_keys_out=None, changed_keys_out=None
    ):
        result = original_refresh(
            cancel_check=cancel_check,
            reconciled_keys_out=reconciled_keys_out,
            changed_keys_out=changed_keys_out,
        )
        reconciled_sweeps.append(
            set(reconciled_keys_out) if reconciled_keys_out is not None else None
        )
        return result

    monkeypatch.setattr(syncer, "refresh_note_bundles", _record_refresh)

    polls = {"count": 0}

    def cancel_check() -> bool:
        polls["count"] += 1
        # Two polls for CANCEL_A (loop top + index reconciliation entry);
        # the third stops before CANCEL_B.
        return polls["count"] > 2

    summary = await syncer.full_sync(cancel_check=cancel_check)

    assert summary["cancelled"] is True
    assert summary["processed"] == 0
    assert reconciled_sweeps == [{"CANCEL_A"}]
    assert (cache_dir / "CANCEL_A" / "document.md").exists()
    assert not (cache_dir / "CANCEL_B" / "document.md").exists()
    assert "CANCEL_A" in store.rows
    assert "CANCEL_B" not in store.rows


@pytest.mark.asyncio
async def test_full_sync_parent_attachment_failure_still_reconciles_child_note(
    tmp_path: Path, monkeypatch
):
    """A parent attachment failure does not skip the refresh sweep's child note reconciliation."""
    import sqlite3

    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    storage_dir = tmp_path / "zotero" / "storage"
    _add_parent(sqlite_path, 1, "PARENT_FAIL", "Parent Failure")
    _add_note(
        sqlite_path,
        10,
        "CHILD_OK",
        "Child Note",
        "<p>Initial child phrase.</p>",
        parent_item_id=1,
    )
    attachment_dir = storage_dir / "ATT_FAIL"
    attachment_dir.mkdir(parents=True, exist_ok=True)
    (attachment_dir / "paper.pdf").write_bytes(b"%PDF-1.4 fake")
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (2, 2, 'ATT_FAIL')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemAttachments (itemID, parentItemID, contentType, path) "
            "VALUES (2, 1, 'application/pdf', 'storage:paper.pdf')"
        )
        conn.commit()

    assert syncer.refresh_note_bundles()["indexed"] == 1
    store.ingest_calls.clear()
    _add_note(
        sqlite_path,
        10,
        "CHILD_OK",
        "Child Note",
        "<p>Edited child phrase.</p>",
        parent_item_id=1,
    )

    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    _disable_graph_relations(monkeypatch)
    store.is_ingested = lambda item_key: False
    get_or_convert = MagicMock(
        side_effect=RuntimeError("simulated attachment conversion failure")
    )
    monkeypatch.setattr(syncer.processor, "get_or_convert", get_or_convert)

    summary = await syncer.full_sync()

    assert summary["errors"] == 1
    assert summary["processed"] == 0
    assert summary["skipped"] == 0
    assert get_or_convert.called
    doc = (cache_dir / "CHILD_OK" / "document.md").read_text(encoding="utf-8")
    assert "Edited child phrase." in doc
    assert "Initial child phrase." not in doc
    assert [call[0] for call in store.ingest_calls] == ["CHILD_OK"]
    assert any(
        "Edited child phrase." in chunk.text for chunk in store.ingest_calls[0][2]
    )
    _, _, _, _, expected = _expected_note(syncer, "CHILD_OK")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("CHILD_OK"))


@pytest.mark.asyncio
async def test_full_sync_evaluates_standalone_note_graph_edges_once(
    tmp_path: Path, monkeypatch
):
    """Refresh-first reconciliation yields exactly one standalone-note edge evaluation in full_sync."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "GRAPH_NOTE", "Graph Note", "<p>Graph body phrase.</p>")

    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    graph_config = {
        "enabled": True,
        "include_human_curated": False,
        "include_shared_tags": False,
        "sync_bundle_files": False,
    }
    monkeypatch.setattr(
        "zocrates.config.get_graph_relations_config", lambda *a, **k: graph_config
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.get_graph_relations_config", lambda *a, **k: graph_config
    )

    eval_calls: list[tuple[str, tuple, dict]] = []

    def _record_evaluate(item_key, syncer_arg, *args, **kwargs):
        eval_calls.append((item_key, args, kwargs))
        return []

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _record_evaluate
    )

    standalone_calls: list[str] = []
    original_standalone = syncer._ingest_standalone_note

    async def _spy_standalone(note, force=False):
        standalone_calls.append(note.note_key)
        return await original_standalone(note, force=force)

    monkeypatch.setattr(syncer, "_ingest_standalone_note", _spy_standalone)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    assert standalone_calls == []
    assert [call[0] for call in eval_calls] == ["GRAPH_NOTE"]


@pytest.mark.asyncio
async def test_full_sync_retries_failed_sweep_standalone_note_without_double_graph_eval(
    tmp_path: Path, monkeypatch
):
    """A transient sweep index failure retries one standalone note and tail-evaluates edges once."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(
        sqlite_path, 10, "RETRY_GRAPH_NOTE", "Retry Graph Note", "<p>Retry graph body phrase.</p>"
    )

    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    graph_config = {
        "enabled": True,
        "include_human_curated": False,
        "include_shared_tags": False,
        "sync_bundle_files": False,
    }
    monkeypatch.setattr(
        "zocrates.config.get_graph_relations_config", lambda *a, **k: graph_config
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.get_graph_relations_config", lambda *a, **k: graph_config
    )

    eval_calls: list[tuple[str, tuple, dict]] = []

    def _record_evaluate(item_key, syncer_arg, *args, **kwargs):
        eval_calls.append((item_key, args, kwargs))
        return []

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _record_evaluate
    )

    # Inject a transient index failure during the initial refresh sweep only.
    store.fail_ingest_for.add("RETRY_GRAPH_NOTE")
    sweep_results: list[dict] = []
    original_refresh = syncer.refresh_note_bundles

    def _record_refresh(
        cancel_check=None, *, reconciled_keys_out=None, changed_keys_out=None
    ):
        result = original_refresh(
            cancel_check=cancel_check,
            reconciled_keys_out=reconciled_keys_out,
            changed_keys_out=changed_keys_out,
        )
        sweep_results.append(
            {
                **result,
                "reconciled": set(reconciled_keys_out) if reconciled_keys_out is not None else None,
            }
        )
        store.fail_ingest_for.discard("RETRY_GRAPH_NOTE")
        return result

    monkeypatch.setattr(syncer, "refresh_note_bundles", _record_refresh)

    standalone_calls: list[tuple[str, bool]] = []
    original_standalone = syncer._ingest_standalone_note

    async def _spy_standalone(
        note, force=False, *, evaluate_edges=True, changed_keys_out=None
    ):
        standalone_calls.append((note.note_key, evaluate_edges))
        return await original_standalone(
            note,
            force=force,
            evaluate_edges=evaluate_edges,
            changed_keys_out=changed_keys_out,
        )

    monkeypatch.setattr(syncer, "_ingest_standalone_note", _spy_standalone)

    summary = await syncer.full_sync()

    assert len(sweep_results) == 1
    assert sweep_results[0]["refreshed"] == 1
    assert sweep_results[0]["index_errored"] == 1
    assert sweep_results[0]["indexed"] == 0
    assert sweep_results[0]["reconciled"] == set()

    # The unreconciled note is retried exactly once with per-note edge eval disabled.
    assert standalone_calls == [("RETRY_GRAPH_NOTE", False)]
    # Sweep index failures are logged in staleness_res, not counted as full_sync errors.
    assert summary["errors"] == 0
    assert summary["processed"] == 1
    assert summary["skipped"] == 0

    # Bundle and index converge after the retry.
    doc = (cache_dir / "RETRY_GRAPH_NOTE" / "document.md").read_text(encoding="utf-8")
    assert "Retry graph body phrase." in doc
    _, _, _, _, expected = _expected_note(syncer, "RETRY_GRAPH_NOTE")
    assert index_matches_note_snapshot(
        expected, store.get_note_index_snapshot("RETRY_GRAPH_NOTE")
    )
    assert [call[0] for call in store.ingest_calls] == ["RETRY_GRAPH_NOTE"]

    # Graph edges evaluate once, from the comprehensive tail only.
    assert len(eval_calls) == 1
    assert eval_calls[0][0] == "RETRY_GRAPH_NOTE"
    assert eval_calls[0][1] == ()
    assert eval_calls[0][2] == {"sync_bundle_files": False, "sync_ground_truth": False}


def test_edit_during_materialization_window_converges_next_sweep(
    tmp_path: Path, monkeypatch
):
    """An edit landing during materialization converges on the next sweep without re-revalidation."""
    syncer, _, store, cache_dir, sqlite_path = _make_note_syncer(tmp_path, real_store=False)
    _add_note(sqlite_path, 10, "WINDOW_N", "Window Note", "<p>Initial window phrase.</p>")

    original_materialize = materialize_note_bundle
    edited = {"done": False}

    def _edit_after_materialize(note, syncer_arg, cache_dir_arg=None, *, parts=None):
        result = original_materialize(note, syncer_arg, cache_dir_arg, parts=parts)
        if note.note_key == "WINDOW_N" and not edited["done"]:
            edited["done"] = True
            _add_note(
                sqlite_path,
                10,
                "WINDOW_N",
                "Window Note",
                "<p>Newer window phrase after revalidate.</p>",
            )
        return result

    monkeypatch.setattr(
        "zocrates.rag.library_syncer.materialize_note_bundle", _edit_after_materialize
    )

    first = syncer.refresh_note_bundles()
    assert first["refreshed"] == 1
    assert first["indexed"] == 1
    first_doc = (cache_dir / "WINDOW_N" / "document.md").read_text(encoding="utf-8")
    assert "Initial window phrase." in first_doc
    assert "Newer window phrase" not in first_doc
    assert any(
        "Initial window phrase." in chunk.text for chunk in store.ingest_calls[0][2]
    )

    second = syncer.refresh_note_bundles()
    assert second["refreshed"] == 1
    assert second["indexed"] == 1
    second_doc = (cache_dir / "WINDOW_N" / "document.md").read_text(encoding="utf-8")
    assert "Newer window phrase after revalidate." in second_doc
    assert "Initial window phrase." not in second_doc
    assert any(
        "Newer window phrase after revalidate." in chunk.text
        for chunk in store.ingest_calls[1][2]
    )
    _, _, _, _, expected = _expected_note(syncer, "WINDOW_N")
    assert index_matches_note_snapshot(expected, store.get_note_index_snapshot("WINDOW_N"))
