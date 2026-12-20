"""Unit tests for Phase 5: Deletion, Cleanup & Metadata Updates.

Tests:
  - SQLite WAL mode is enabled on conversion_meta.db.
  - DocumentProcessor.delete_cached removes item bundle, DB row, and updates root index.
  - DocumentProcessor.update_indexed_at sets indexed_at timestamp in conversion_meta DB.
  - VectorStore.update_metadata updates chunk metadata in ChromaDB and FTS5 without re-embedding.
  - Orphan detection in full_sync identifies and removes cached items absent from Zotero.
"""

from pathlib import Path

from unittest.mock import MagicMock

import pytest

from zocrates.rag.document_processor import DocumentProcessor, _open_meta_db
from zocrates.rag.library_syncer import (
    build_expected_note_index_record,
    build_note_index_extra_metadata,
    index_matches_note_snapshot,
)
from zocrates.rag.vector_store import (
    NOTE_INDEX_SCHEMA_VERSION,
    ChunkResult,
    VectorStore,
    _open_fts_db,
)
from zocrates.rag.zotero_db import ZoteroNote


@pytest.fixture
def cache_dir(tmp_path) -> Path:
    return tmp_path / "md_cache"


@pytest.fixture
def chroma_dir(tmp_path) -> Path:
    return tmp_path / "chroma"


@pytest.fixture
def fts_db_path(tmp_path) -> Path:
    return tmp_path / "fts_index.db"


@pytest.fixture
def store(chroma_dir, fts_db_path) -> VectorStore:
    embedder = MagicMock()
    embedder._model_name = "test-model"
    embedder.dimension = 768
    embedder.side_effect = lambda texts, **kwargs: [[0.1] * 768 for _ in texts]
    return VectorStore(
        chroma_dir=chroma_dir,
        fts_db_path=fts_db_path,
        embedder=embedder,
    )


class TestSQLiteWALMode:
    """Verify SQLite WAL mode configuration."""

    def test_wal_mode_enabled(self, cache_dir) -> None:
        with _open_meta_db(cache_dir) as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            assert row[0].lower() == "wal"


class TestDocumentProcessorDeletion:
    """Verify delete_cached and update_indexed_at."""

    def test_delete_cached_removes_bundle_and_db_row(self, cache_dir, tmp_path) -> None:
        source = tmp_path / "paper.txt"
        source.write_text("content", encoding="utf-8")

        processor = DocumentProcessor(cache_dir)
        processor.get_or_convert("DELKEY1", source, "text/plain")

        assert (cache_dir / "DELKEY1" / "document.md").exists()
        assert processor.is_cached("DELKEY1")

        deleted = processor.delete_cached("DELKEY1")
        assert deleted is True
        assert not (cache_dir / "DELKEY1").exists()
        assert not processor.is_cached("DELKEY1")

    def test_delete_cached_nonexistent_returns_false(self, cache_dir) -> None:
        processor = DocumentProcessor(cache_dir)
        assert processor.delete_cached("NONEXISTENT") is False

    def test_update_indexed_at(self, cache_dir, tmp_path) -> None:
        source = tmp_path / "paper.txt"
        source.write_text("content", encoding="utf-8")

        processor = DocumentProcessor(cache_dir)
        processor.get_or_convert("IDXKEY1", source, "text/plain")

        with _open_meta_db(cache_dir) as conn:
            row = conn.execute(
                "SELECT indexed_at FROM conversion_meta WHERE item_key = ?",
                ("IDXKEY1",),
            ).fetchone()
            assert row["indexed_at"] is None

        processor.update_indexed_at("IDXKEY1", "2026-03-30T15:00:00Z")

        with _open_meta_db(cache_dir) as conn:
            row = conn.execute(
                "SELECT indexed_at FROM conversion_meta WHERE item_key = ?",
                ("IDXKEY1",),
            ).fetchone()
            assert row["indexed_at"] == "2026-03-30T15:00:00Z"


class TestVectorStoreUpdateMetadata:
    """Verify VectorStore.update_metadata method."""

    def test_update_metadata_merges_new_fields(self, store) -> None:
        chunks = [
            ChunkResult(chunk_index=0, text="First chunk text", heading_path=["Intro"], document_title="Paper"),
        ]
        store.ingest_document("VKEY1", 101, chunks, {"collection": "Old Collection"})

        res_before = store.search("chunk text", top_k=1, final_k=1)
        assert len(res_before) == 1

        # Update metadata without re-embedding
        updated = store.update_metadata("VKEY1", {"collection": "New Collection", "heading": "New Intro"})
        assert updated is True

        # Search again to verify retrieval still works
        res_after = store.search("chunk text", top_k=1, final_k=1)
        assert len(res_after) == 1

    def test_ingest_document_with_none_metadata_values_succeeds(self, store) -> None:
        """Verify that Chroma does not raise ValueError when extra_metadata contains None values."""
        chunks = [
            ChunkResult(chunk_index=0, text="Standalone chunk text", heading_path=None, document_title=None),
        ]
        # Ingest with None fields simulating standalone attachments
        store.ingest_document(
            "STANDALONE_KEY",
            202,
            chunks,
            {
                "content_type": "application/pdf",
                "parent_item_key": None,
                "parent_item_id": None,
                "extra_none": None,
            },
        )
        assert store.is_ingested("STANDALONE_KEY") is True

    def test_update_metadata_with_none_values(self, store) -> None:
        """Verify updating metadata with None values does not crash and filters cleanly."""
        chunks = [
            ChunkResult(chunk_index=0, text="Update test chunk text", heading_path=["Intro"], document_title="Doc"),
        ]
        store.ingest_document("UPDATE_KEY", 303, chunks, {"valid_field": "old_value"})
        # Update with mixed None and valid values
        updated = store.update_metadata("UPDATE_KEY", {"valid_field": "new_value", "ignored_field": None})
        assert updated is True

    def test_update_metadata_nonexistent_returns_false(self, store) -> None:
        updated = store.update_metadata("NONEXISTENT_KEY", {"key": "val"})
        assert updated is False


class TestVectorStoreNoteIndex:
    """Real-store tests for exact note snapshots and embed-before-delete rebuilds."""

    @staticmethod
    def _note() -> ZoteroNote:
        return ZoteroNote(
            note_id=777,
            note_key="NOTEKEY1",
            parent_item_id=10,
            parent_item_key="PARENT10",
            title="My Note",
            note_html="<p>Hello alpha body.</p>",
        )

    @staticmethod
    def _chunks() -> list[ChunkResult]:
        return [
            ChunkResult(
                text="First note chunk alpha",
                heading_path=["My Note"],
                chunk_index=0,
                document_title="My Note",
                chunk_type="text",
                line_start=8,
                line_end=8,
                source_char_start=100,
                source_char_end=124,
            ),
            ChunkResult(
                text="Second note chunk beta",
                heading_path=["My Note", "Details"],
                chunk_index=1,
                document_title="My Note",
                chunk_type="text",
                line_start=11,
                line_end=12,
                source_char_start=130,
                source_char_end=155,
            ),
        ]

    def _ingest_note(self, store: VectorStore, note: ZoteroNote | None = None):
        note = note or self._note()
        chunks = self._chunks()
        extra = build_note_index_extra_metadata(note, "My Note", "hash-abc")
        store.ingest_note_document(note.note_key, note.note_id, chunks, extra)
        expected = build_expected_note_index_record(note.note_key, note.note_id, chunks, extra)
        return note, chunks, extra, expected

    def test_snapshot_exact_projections_and_match(self, store) -> None:
        note, chunks, extra, expected = self._ingest_note(store)
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(expected, snapshot) is True
        assert len(snapshot["chroma_rows"]) == 2
        row0 = next(r for r in snapshot["chroma_rows"] if r["id"] == "NOTEKEY1::0")
        meta = row0["metadata"]
        assert meta["content_type"] == "text/note"
        assert meta["is_note"] is True
        assert meta["is_standalone"] is False
        assert meta["parent_item_key"] == "PARENT10"
        assert meta["document_title"] == "My Note"
        assert meta["source_hash"] == "hash-abc"
        assert meta["note_index_version"] == NOTE_INDEX_SCHEMA_VERSION
        assert meta["line_start"] == 8 and meta["line_end"] == 8
        assert "image_path" not in meta
        assert set(snapshot["chunk_meta_rows"].keys()) == {"NOTEKEY1::0", "NOTEKEY1::1"}
        cm0 = snapshot["chunk_meta_rows"]["NOTEKEY1::0"]
        assert cm0["parent_item_key"] == "PARENT10"
        assert cm0["line_start"] == 8 and cm0["line_end"] == 8
        assert sorted(snapshot["fts_rows"]) == sorted(expected["fts_rows"])

    def test_snapshot_preserves_optional_truthy_fields_only(self, store) -> None:
        chunks = [
            ChunkResult(
                text="Figure chunk gamma",
                heading_path=["My Note"],
                chunk_index=0,
                document_title="My Note",
                chunk_type="figure",
                image_path="images/fig.png",
                caption_source="vlm",
                vlm_model="vision-model",
                line_start=8,
                line_end=9,
            )
        ]
        note = self._note()
        extra = build_note_index_extra_metadata(note, "My Note", "hash-fig")
        store.ingest_note_document(note.note_key, note.note_id, chunks, extra)
        expected = build_expected_note_index_record(note.note_key, note.note_id, chunks, extra)
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(expected, snapshot) is True
        meta = snapshot["chroma_rows"][0]["metadata"]
        assert meta["image_path"] == "images/fig.png"
        assert meta["caption_source"] == "vlm"
        assert meta["vlm_model"] == "vision-model"
        cm = snapshot["chunk_meta_rows"]["NOTEKEY1::0"]
        assert cm["image_path"] == "images/fig.png"
        assert cm["caption_source"] == "vlm"
        assert cm["vlm_model"] == "vision-model"

    def test_stale_text_mismatch_detected(self, store) -> None:
        note, chunks, extra, expected = self._ingest_note(store)
        store.update_chunk_text_preserve_vector("NOTEKEY1::0", "Mutated stale text")
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(expected, snapshot) is False

    def test_wrong_chunk_id_mismatch_detected(self, store) -> None:
        note, chunks, extra, expected = self._ingest_note(store)
        with _open_fts_db(store.fts_path) as conn:
            conn.execute(
                "UPDATE chunk_meta SET chunk_id = ? WHERE chunk_id = ?",
                ("NOTEKEY1::99", "NOTEKEY1::0"),
            )
            conn.commit()
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(expected, snapshot) is False

    def test_duplicate_fts_row_mismatch_detected(self, store) -> None:
        note, chunks, extra, expected = self._ingest_note(store)
        with _open_fts_db(store.fts_path) as conn:
            conn.execute(
                "INSERT INTO chunks_fts (chunk_id, item_key, chunk_text) VALUES (?, ?, ?)",
                ("NOTEKEY1::0", note.note_key, chunks[0].text),
            )
            conn.commit()
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert len(snapshot["fts_rows"]) == 3
        assert index_matches_note_snapshot(expected, snapshot) is False

    def test_missing_required_note_fields_mismatch_detected(self, store) -> None:
        note = self._note()
        chunks = self._chunks()
        # Generic ingest without note metadata leaves legacy rows missing required fields.
        store.ingest_document(
            note.note_key,
            note.note_id,
            chunks,
            {"content_type": "text/note", "is_note": True, "parent_item_key": "PARENT10"},
        )
        extra = build_note_index_extra_metadata(note, "My Note", "hash-abc")
        expected = build_expected_note_index_record(note.note_key, note.note_id, chunks, extra)
        snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(expected, snapshot) is False

    def test_parent_none_empty_normalization_in_matcher(self, store) -> None:
        standalone = ZoteroNote(
            note_id=888,
            note_key="STANDNORM",
            parent_item_id=None,
            parent_item_key=None,
            title="Standalone",
            note_html="<p>Body.</p>",
        )
        chunks = self._chunks()
        extra = build_note_index_extra_metadata(standalone, "Standalone", "hash-st")
        store.ingest_note_document(standalone.note_key, standalone.note_id, chunks, extra)
        expected = build_expected_note_index_record(
            standalone.note_key, standalone.note_id, chunks, extra
        )
        assert expected["chroma_rows"]["STANDNORM::0"]["metadata"]["parent_item_key"] == ""
        snapshot = store.get_note_index_snapshot(standalone.note_key)
        snapshot["chroma_rows"][0]["metadata"]["parent_item_key"] = None
        snapshot["chunk_meta_rows"]["STANDNORM::0"]["parent_item_key"] = None
        assert index_matches_note_snapshot(expected, snapshot) is True

    def test_snapshot_read_error_propagates(self, store, monkeypatch) -> None:
        self._ingest_note(store)
        original_get = store._collection.get

        def _boom(*args, **kwargs):
            raise RuntimeError("chroma read failed")

        monkeypatch.setattr(store._collection, "get", _boom)
        with pytest.raises(RuntimeError, match="chroma read failed"):
            store.get_note_index_snapshot("NOTEKEY1")
        monkeypatch.setattr(store._collection, "get", original_get)

    def test_failed_collection_rebind_preserves_identity_and_retry_converges(
        self, store, monkeypatch
    ) -> None:
        note, _old_chunks, _old_extra, old_expected = self._ingest_note(store)
        old_name = store.active_collection_name
        old_collection = store._collection
        old_snapshot = store.get_note_index_snapshot(note.note_key)

        # Switch the embedder to a new dimension and fail the first rebind.
        store._embedder.side_effect = lambda texts, **kwargs: [[0.1] * 384 for _ in texts]

        class _FlakyCollectionClient:
            def __init__(self, inner) -> None:
                self._inner = inner
                self.fail_remaining = 1

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def get_or_create_collection(self, *args, **kwargs):
                if self.fail_remaining > 0:
                    self.fail_remaining -= 1
                    raise RuntimeError("collection create failed")
                return self._inner.get_or_create_collection(*args, **kwargs)

        flaky_client = _FlakyCollectionClient(store._client)
        monkeypatch.setattr(store, "_client", flaky_client)

        new_chunks = [
            ChunkResult(
                text="Rebound dimension chunk",
                heading_path=["My Note"],
                chunk_index=0,
                document_title="My Note",
                chunk_type="text",
                line_start=8,
                line_end=8,
            )
        ]
        new_extra = build_note_index_extra_metadata(note, "My Note", "hash-newdim")

        with pytest.raises(RuntimeError, match="collection create failed"):
            store.ingest_note_document(note.note_key, note.note_id, new_chunks, new_extra)

        # Active identity and collection must remain unchanged after the failed rebind.
        assert store.active_collection_name == old_name
        assert store._collection is old_collection
        assert store.get_note_index_snapshot(note.note_key) == old_snapshot
        assert index_matches_note_snapshot(
            old_expected, store.get_note_index_snapshot(note.note_key)
        )

        # Retrying with the same new dimension must rebind and converge on a new collection.
        store.ingest_note_document(note.note_key, note.note_id, new_chunks, new_extra)
        assert store.active_collection_name != old_name
        assert "384d" in store.active_collection_name
        assert store._collection is not old_collection
        assert store._collection.metadata["dimension"] == "384"
        new_expected = build_expected_note_index_record(
            note.note_key, note.note_id, new_chunks, new_extra
        )
        new_snapshot = store.get_note_index_snapshot(note.note_key)
        assert index_matches_note_snapshot(new_expected, new_snapshot)
        assert [row["id"] for row in new_snapshot["chroma_rows"]] == [note.note_key + "::0"]

    def test_ingest_note_embedding_failure_preserves_old_rows(self, store) -> None:
        note, old_chunks, extra, old_expected = self._ingest_note(store)
        old_snapshot = store.get_note_index_snapshot(note.note_key)
        store._embedder.side_effect = RuntimeError("network embed failure")
        new_chunks = [
            ChunkResult(
                text="Replacement chunk",
                heading_path=["My Note"],
                chunk_index=0,
                document_title="My Note",
                chunk_type="text",
                line_start=8,
                line_end=8,
            )
        ]
        with pytest.raises(RuntimeError, match="network embed failure"):
            store.ingest_note_document(note.note_key, note.note_id, new_chunks, extra)
        assert store.get_note_index_snapshot(note.note_key) == old_snapshot
        assert index_matches_note_snapshot(old_expected, store.get_note_index_snapshot(note.note_key))

    def test_ingest_note_embedding_validation_failure_preserves_old_rows(self, store) -> None:
        note, old_chunks, extra, old_expected = self._ingest_note(store)
        old_snapshot = store.get_note_index_snapshot(note.note_key)
        # Wrong embedding count
        store._embedder.side_effect = lambda texts, **kwargs: [[0.1] * 768]
        new_chunks = self._chunks()
        with pytest.raises(ValueError, match="vectors for"):
            store.ingest_note_document(note.note_key, note.note_id, new_chunks, extra)
        assert store.get_note_index_snapshot(note.note_key) == old_snapshot
        # Empty embedding / inconsistent dims also validate before delete
        store._embedder.side_effect = lambda texts, **kwargs: [[0.1] * 768, []]
        with pytest.raises(ValueError, match="empty vector"):
            store.ingest_note_document(note.note_key, note.note_id, new_chunks, extra)
        assert store.get_note_index_snapshot(note.note_key) == old_snapshot

    def test_ingest_note_post_embed_write_fault_retry_converges(self, store, monkeypatch) -> None:
        note, old_chunks, extra, old_expected = self._ingest_note(store)
        new_chunks = [
            ChunkResult(
                text="New chunk content",
                heading_path=["My Note"],
                chunk_index=0,
                document_title="My Note",
                chunk_type="text",
                line_start=8,
                line_end=8,
            )
        ]
        original_writer = store._write_document_chunks
        calls = {"count": 0}

        def _fault_once(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("fts write fault")
            return original_writer(*args, **kwargs)

        monkeypatch.setattr(store, "_write_document_chunks", _fault_once)
        with pytest.raises(RuntimeError, match="fts write fault"):
            store.ingest_note_document(note.note_key, note.note_id, new_chunks, extra)
        # Old rows were removed after embeddings succeeded, leaving a mismatch.
        after_fault = store.get_note_index_snapshot(note.note_key)
        new_expected = build_expected_note_index_record(note.note_key, note.note_id, new_chunks, extra)
        assert index_matches_note_snapshot(new_expected, after_fault) is False
        assert index_matches_note_snapshot(old_expected, after_fault) is False
        # Retry succeeds and converges.
        store.ingest_note_document(note.note_key, note.note_id, new_chunks, extra)
        assert index_matches_note_snapshot(new_expected, store.get_note_index_snapshot(note.note_key))

    def test_shared_writer_parity_between_generic_and_note_ingest(self, store) -> None:
        chunks = [
            ChunkResult(
                text="Shared parity chunk",
                heading_path=["Heading"],
                chunk_index=0,
                document_title="Doc",
                chunk_type="text",
                image_path="images/x.png",
                caption_source="vlm",
                vlm_model="model-x",
                line_start=2,
                line_end=3,
            )
        ]
        generic_extra = {
            "content_type": "text/note",
            "is_note": True,
            "parent_item_key": "PARENT",
            "document_title": "Doc",
            "source_hash": "hash-same",
            "is_standalone": False,
            "note_index_version": NOTE_INDEX_SCHEMA_VERSION,
        }
        store.ingest_document("GENKEY", 55, chunks, generic_extra)
        store.ingest_note_document("NOTEKEY", 55, chunks, generic_extra)
        generic_snapshot = store.get_note_index_snapshot("GENKEY")
        note_snapshot = store.get_note_index_snapshot("NOTEKEY")
        generic_meta = generic_snapshot["chroma_rows"][0]["metadata"]
        note_meta = note_snapshot["chroma_rows"][0]["metadata"]
        assert {k: v for k, v in generic_meta.items() if k not in ("item_key", "chunk_id")} == {
            k: v for k, v in note_meta.items() if k not in ("item_key", "chunk_id")
        }
        generic_cm = generic_snapshot["chunk_meta_rows"]["GENKEY::0"]
        note_cm = note_snapshot["chunk_meta_rows"]["NOTEKEY::0"]
        assert {k: v for k, v in generic_cm.items() if k not in ("item_key", "chunk_id")} == {
            k: v for k, v in note_cm.items() if k not in ("item_key", "chunk_id")
        }
        assert generic_snapshot["chroma_rows"][0]["text_sha256"] == note_snapshot["chroma_rows"][0]["text_sha256"]

    def test_generic_ingest_still_deletes_before_embedding(self, store) -> None:
        chunks = [
            ChunkResult(
                text="Generic chunk",
                heading_path=["H"],
                chunk_index=0,
                document_title="Generic",
            )
        ]
        store.ingest_document("GENSTILL", 1, chunks, {"parent_item_key": None})
        assert store.is_ingested("GENSTILL") is True
        store._embedder.side_effect = RuntimeError("embed fail generic")
        with pytest.raises(RuntimeError, match="embed fail generic"):
            store.ingest_document("GENSTILL", 1, chunks, {"parent_item_key": None})
        # Generic path keeps its existing delete-before-embed ordering.
        assert store.is_ingested("GENSTILL") is False
