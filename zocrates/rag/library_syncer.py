"""
Background ingestion worker.

Coordinates the document processing pipeline:
ZoteroDB → DocumentProcessor → Chunker → VectorStore
"""

import asyncio
import gc
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from zocrates.rag.chunker import (
    ChunkSpanError,
    chunk_markdown,
    chunk_note_bundle_document,
)
from zocrates.config import (
    CHUNK_MAX_CHARS,
    CHUNK_OVERLAP_CHARS,
    DEFAULT_SYNC_AUTO_ABORT_FAILURES,
    get_chroma_dir,
    get_corpus_dir,
    get_datalab_non_pdf_fallback,
    get_document_converter_id,
    get_fts_db_path,
    get_sync_auto_abort_failures,
)
from zocrates.rag.document_processor import (
    DocumentProcessor,
    NoteBundleParts,
    compose_note_bundle_document,
    materialize_note_bundle,
    note_bundle_has_indexable_content,
    note_bundle_is_current,
    resolve_note_title,
)
from zocrates.rag.embeddings import get_embedder
from zocrates.rag.vector_store import NOTE_INDEX_SCHEMA_VERSION, VectorStore
from zocrates.rag.zotero_db import ZoteroAttachment, ZoteroDB, ZoteroNote

logger = logging.getLogger(__name__)

# Process-local per-note reentrant locks keyed by (resolved Zotero data dir, note key).
# Serializes sweep/direct note index writes with purge_item for the same note.
_NOTE_LOCKS_GUARD = threading.Lock()
_NOTE_LOCKS: dict[tuple[str, str], threading.RLock] = {}


def _resolve_lock_data_dir(zotero_data_dir: Any) -> str:
    """Resolve the Zotero data directory to a stable lock-registry key string."""
    if not zotero_data_dir:
        return ""
    try:
        return str(Path(zotero_data_dir).expanduser().resolve())
    except OSError:
        return str(zotero_data_dir)


def _get_note_lock(zotero_data_dir: Any, item_key: str) -> threading.RLock:
    """Return the process-wide reentrant lock for a note under a data dir."""
    key = (_resolve_lock_data_dir(zotero_data_dir), item_key)
    with _NOTE_LOCKS_GUARD:
        lock = _NOTE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _NOTE_LOCKS[key] = lock
        return lock


_REQUIRED_NOTE_CHROMA_FIELDS = (
    "item_key",
    "parent_item_key",
    "item_id",
    "chunk_index",
    "chunk_type",
    "heading",
    "document_title",
    "chunk_id",
    "line_start",
    "line_end",
    "content_type",
    "is_note",
    "source_hash",
    "is_standalone",
    "note_index_version",
)


def _normalize_parent_for_compare(row: dict[str, Any]) -> dict[str, Any]:
    """Copy a metadata/row dict normalizing only ``parent_item_key`` None to empty."""
    normalized = dict(row)
    if "parent_item_key" in normalized and normalized["parent_item_key"] is None:
        normalized["parent_item_key"] = ""
    return normalized


def _strict_values_equal(left: Any, right: Any) -> bool:
    """Compare values requiring exact Python types and values recursively.

    Plain ``==`` treats ``True == 1``, ``False == 0``, and ``1 == 1.0`` as
    equal, which would let corrupt wrong-typed snapshot metadata skip rebuilds.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if len(left) != len(right):
            return False
        if not all(
            any(type(actual_key) is type(key) and actual_key == key for actual_key in right)
            for key in left
        ):
            return False
        for key, left_value in left.items():
            matching_key = next(
                actual_key
                for actual_key in right
                if type(actual_key) is type(key) and actual_key == key
            )
            if not _strict_values_equal(left_value, right[matching_key]):
                return False
        return True
    if isinstance(left, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(
            _strict_values_equal(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    return left == right


def build_note_index_extra_metadata(note: ZoteroNote, title: str, source_hash: str) -> dict[str, Any]:
    """Build the canonical note ``extra_metadata`` payload for Chroma/FTS writers."""
    parent_item_key = note.parent_item_key or ""
    return {
        "content_type": "text/note",
        "is_note": True,
        "parent_item_key": parent_item_key,
        "document_title": title,
        "source_hash": source_hash,
        "is_standalone": not bool(note.parent_item_key),
        "note_index_version": NOTE_INDEX_SCHEMA_VERSION,
    }


def build_expected_note_index_record(
    item_key: str,
    item_id: int,
    expected_chunks: list[Any],
    extra_metadata: dict[str, Any],
) -> dict[str, Any]:
    """Build the exact expected Chroma/FTS record for a note from its chunks."""
    indices = [chunk.chunk_index for chunk in expected_chunks]
    if any(type(index) is not int for index in indices) or indices != list(
        range(len(expected_chunks))
    ):
        raise ChunkSpanError(
            f"Expected note chunk indices are not contiguous integers from zero for {item_key}: {indices}"
        )

    parent_item_key = (extra_metadata or {}).get("parent_item_key")
    chroma_rows: dict[str, dict[str, Any]] = {}
    chunk_meta_rows: dict[str, dict[str, Any]] = {}
    fts_rows: list[tuple[str, str, str]] = []

    for chunk in expected_chunks:
        chunk_id = f"{item_key}::{chunk.chunk_index}"
        metadata = {
            "item_key": item_key,
            "parent_item_key": parent_item_key or "",
            "item_id": item_id,
            "chunk_index": chunk.chunk_index,
            "chunk_type": chunk.chunk_type,
            "heading": chunk.heading_str or "",
            "document_title": chunk.document_title or "",
            "chunk_id": chunk_id,
            "line_start": getattr(chunk, "line_start", 1),
            "line_end": getattr(chunk, "line_end", 1),
        }
        if chunk.image_path:
            metadata["image_path"] = chunk.image_path
        if chunk.caption_source:
            metadata["caption_source"] = chunk.caption_source
        if chunk.vlm_model:
            metadata["vlm_model"] = chunk.vlm_model
        if extra_metadata:
            for key, value in extra_metadata.items():
                if value is not None:
                    metadata[key] = value

        text_hash = hashlib.sha256(chunk.text.encode("utf-8")).hexdigest()
        chroma_rows[chunk_id] = {
            "text_sha256": text_hash,
            "metadata": metadata,
        }
        chunk_meta_rows[chunk_id] = {
            "chunk_id": chunk_id,
            "item_key": item_key,
            "parent_item_key": parent_item_key,
            "item_id": item_id,
            "chunk_index": chunk.chunk_index,
            "chunk_type": chunk.chunk_type,
            "heading": chunk.heading_str,
            "image_path": chunk.image_path,
            "caption_source": chunk.caption_source,
            "vlm_model": chunk.vlm_model,
            "line_start": getattr(chunk, "line_start", 1),
            "line_end": getattr(chunk, "line_end", 1),
        }
        fts_rows.append((chunk_id, item_key, text_hash))

    return {
        "chroma_rows": chroma_rows,
        "chunk_meta_rows": chunk_meta_rows,
        "fts_rows": fts_rows,
    }


def index_matches_note_snapshot(
    expected_record: dict[str, Any],
    snapshot: dict[str, Any],
) -> bool:
    """Return True only when a store snapshot exactly matches the expected note record."""
    snapshot_chroma_rows = snapshot["chroma_rows"]
    snapshot_chunk_meta_rows = snapshot["chunk_meta_rows"]
    snapshot_fts_rows = snapshot["fts_rows"]

    snapshot_chroma: dict[str, dict[str, Any]] = {}
    for row in snapshot_chroma_rows:
        row_id = row["id"]
        if row_id in snapshot_chroma:
            return False
        snapshot_chroma[row_id] = row

    expected_chroma = expected_record["chroma_rows"]
    if set(snapshot_chroma.keys()) != set(expected_chroma.keys()):
        return False
    for chunk_id, expected_row in expected_chroma.items():
        actual_row = snapshot_chroma[chunk_id]
        metadata = actual_row["metadata"]
        if not isinstance(metadata, dict):
            return False
        for required_field in _REQUIRED_NOTE_CHROMA_FIELDS:
            if required_field not in metadata:
                return False
        if actual_row["text_sha256"] != expected_row["text_sha256"]:
            return False
        if not _strict_values_equal(
            _normalize_parent_for_compare(metadata),
            _normalize_parent_for_compare(expected_row["metadata"]),
        ):
            return False

    expected_chunk_meta = expected_record["chunk_meta_rows"]
    if set(snapshot_chunk_meta_rows.keys()) != set(expected_chunk_meta.keys()):
        return False
    for chunk_id, expected_row in expected_chunk_meta.items():
        actual_row = snapshot_chunk_meta_rows[chunk_id]
        if not _strict_values_equal(
            _normalize_parent_for_compare(actual_row),
            _normalize_parent_for_compare(expected_row),
        ):
            return False

    expected_fts = expected_record["fts_rows"]
    if len(snapshot_fts_rows) != len(expected_fts):
        return False
    if sorted(snapshot_fts_rows) != sorted(expected_fts):
        return False
    return True


def _live_note_has_indexable_content(note: ZoteroNote) -> bool:
    """Return True when a live note composes to content beyond its title.

    Empty or cleared notes produce no indexed chunks; evaluating them during
    live-note graph expansion would build a title-only query that can still
    embed and create spurious edges. Composition failures fail open (return
    True) with a warning so a valid non-empty note is never silently dropped.
    """
    try:
        parts = compose_note_bundle_document(note)
    except Exception as exc:
        logger.warning(
            "Live note content check failed for %s (keeping note eligible): %s",
            note.note_key,
            exc,
        )
        return True
    return note_bundle_has_indexable_content(parts.full_doc)


def supersede_metadata_bundle_if_needed(parent_key: str, syncer: Any) -> None:
    """If a text/zotero-metadata bundle exists for parent_key, purge it sequentially."""
    if not parent_key:
        return
    existing_meta = syncer.processor.get_metadata(parent_key)
    if existing_meta and existing_meta.get("content_type") == "text/zotero-metadata":
        logger.info(
            "Superseding metadata-only bundle for parent %s with newly converted attachment",
            parent_key,
        )
        # Purge disk bundle, conversion_meta row, item_relations edges, and Chroma/FTS chunks
        syncer.purge_item(parent_key, regenerate_index=False)


class LibrarySyncer:
    """
    Coordinates RAG indexing pipeline.
    """

    def __init__(self, zotero_data_dir: Path, sqlite_path: Path) -> None:
        """Initialize the LibrarySyncer with all RAG pipeline components.

        Args:
            zotero_data_dir: Root Zotero data directory containing
                ``zotero.sqlite`` and the ``storage/`` subdirectory.
            sqlite_path: Absolute path to ``zotero.sqlite``.
        """
        self._zotero_data_dir = zotero_data_dir
        storage_dir = zotero_data_dir / "storage"

        self.db = ZoteroDB(sqlite_path, storage_dir)

        md_cache = get_corpus_dir(zotero_data_dir)
        active_converter = get_document_converter_id(zotero_data_dir)
        datalab_fallback = get_datalab_non_pdf_fallback(zotero_data_dir)
        self.processor = DocumentProcessor(
            md_cache,
            document_converter_id=active_converter,
            datalab_non_pdf_fallback=datalab_fallback,
            zotero_data_dir=zotero_data_dir,
        )

        embedder = get_embedder()
        self.store = VectorStore(
            chroma_dir=get_chroma_dir(zotero_data_dir),
            fts_db_path=get_fts_db_path(zotero_data_dir),
            embedder=embedder,
        )

        self._running = False
        self.active_context_keys = None

    # ---- public API --------------------------------------------------------

    def _note_lock(self, item_key: str) -> threading.RLock:
        """Return the per-note reentrant lock for this syncer's Zotero data dir."""
        data_dir = getattr(self, "_zotero_data_dir", None)
        if not data_dir:
            data_dir = getattr(getattr(self, "processor", None), "_cache_dir", "")
        return _get_note_lock(data_dir, item_key)

    def _revalidate_live_note(self, note_key: str) -> ZoteroNote | None:
        """Best-effort live note liveness + fetch under the per-note lock."""
        if not self.db:
            return None
        if not self.db.is_item_active(note_key):
            return None
        fresh = self.db.get_note_by_key(note_key)
        if fresh is None:
            return None
        if not self.db.is_item_active(note_key):
            return None
        return fresh

    def purge_item(self, item_key: str, regenerate_index: bool = True) -> None:
        """Sequentially purge an item across all four datastores: disk bundle, metadata DB, vector/FTS store, and root index.

        Purge is ordered, not atomic; a failure can leave partial state across
        datastores until retried by the next sync or purge.
        """
        if not item_key:
            return
        with self._note_lock(item_key):
            self.processor.delete_cached(item_key, update_root_index=False)
            self.store.delete_document(item_key)
            if regenerate_index:
                self.processor.regenerate_root_index()

    def _reconcile_note_index_locked(
        self,
        live: ZoteroNote,
        parts: NoteBundleParts,
        *,
        force: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> str:
        """Reconcile a note's Chroma/FTS index from already-verified bundle bytes.

        Caller must hold the per-note lock and must already have verified that the
        bundle's ``document.md`` matches the canonical ``parts.full_doc`` bytes.
        Returns ``"skipped"``, ``"cleared"``, ``"processed"``, or ``"cancelled"``.
        Failures propagate so callers leave a snapshot mismatch for the next
        sweep to retry (no durable pending state is written).
        """
        if cancel_check is not None and cancel_check():
            return "cancelled"

        title = parts.title
        source_hash = parts.source_hash
        chunks = chunk_note_bundle_document(
            parts.full_doc,
            document_title=title,
            max_chars=CHUNK_MAX_CHARS,
            overlap_chars=CHUNK_OVERLAP_CHARS,
        )
        has_indexable_content = note_bundle_has_indexable_content(parts.full_doc)
        if not chunks and has_indexable_content:
            raise ChunkSpanError(
                f"Non-empty note bundle produced zero chunks for {live.note_key}"
            )

        extra_metadata = build_note_index_extra_metadata(live, title, source_hash)
        expected_record = build_expected_note_index_record(
            live.note_key, live.note_id, chunks, extra_metadata
        )

        if not force:
            snapshot = self.store.get_note_index_snapshot(live.note_key)
            if index_matches_note_snapshot(expected_record, snapshot):
                return "skipped"

        if not chunks:
            if has_indexable_content:
                raise ChunkSpanError(
                    f"Non-empty note bundle produced zero chunks for {live.note_key}"
                )
            self.store.delete_document(live.note_key)
            return "cleared"

        self.store.ingest_note_document(
            live.note_key, live.note_id, chunks, extra_metadata
        )
        return "processed"

    def probe_note_state(self, note_key: str) -> str:
        """Advisory, point-in-time freshness probe for a note's status badge.

        Does not materialize note bundles or reconcile the search index; it
        only reads the live note, cached bundle bytes, conversion metadata,
        and the current store snapshot. Never raises: probe failures are logged
        and degrade to ``"unknown"``.

        Args:
            note_key: Zotero item key for the note.

        Returns:
            One of ``"indexed"``, ``"pending_index"``, ``"stale"``,
            ``"not_materialized"``, ``"empty"``, ``"trashed"``, or
            ``"unknown"``.
        """
        try:
            if not self.db.is_item_active(note_key):
                return "trashed"
            note = self.db.get_note_by_key(note_key)
            if note is None:
                return "unknown"

            parts = compose_note_bundle_document(note)
            meta = self.processor.get_metadata(note_key)
            snapshot = self.store.get_note_index_snapshot(note_key)
            has_index_rows = bool(
                snapshot.get("chroma_rows")
                or snapshot.get("chunk_meta_rows")
                or snapshot.get("fts_rows")
            )
            doc_path = self.processor.cache_dir / note_key / "document.md"
            doc_exists = doc_path.exists()
            if meta is None and not doc_exists:
                return "stale" if has_index_rows else "not_materialized"
            if not doc_exists:
                return "stale"
            try:
                actual_bytes = doc_path.read_bytes()
            except FileNotFoundError:
                return "stale"
            if actual_bytes != parts.full_doc.encode("utf-8"):
                return "stale"
            if not note_bundle_is_current(
                meta,
                source_hash=parts.source_hash,
                title=parts.title,
                parent_item_key=note.parent_item_key or None,
            ):
                return "stale"

            if not note_bundle_has_indexable_content(parts.full_doc):
                return "stale" if has_index_rows else "empty"

            chunks = chunk_note_bundle_document(
                parts.full_doc,
                document_title=parts.title,
                max_chars=CHUNK_MAX_CHARS,
                overlap_chars=CHUNK_OVERLAP_CHARS,
            )
            if not chunks:
                raise ChunkSpanError(
                    f"Non-empty note bundle produced zero chunks for {note_key}"
                )
            extra_metadata = build_note_index_extra_metadata(
                note, parts.title, parts.source_hash
            )
            expected_record = build_expected_note_index_record(
                note.note_key, note.note_id, chunks, extra_metadata
            )
            if index_matches_note_snapshot(expected_record, snapshot):
                return "indexed"
            return "pending_index"
        except Exception as exc:
            logger.warning("Note state probe failed for %s: %s", note_key, exc)
            return "unknown"

    def _sync_note_index(
        self,
        note: ZoteroNote,
        *,
        force: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> str:
        """Validate one note's canonical bundle and reconcile its Chroma/FTS index.

        Runs inside the per-note lock with a single ``cancel_check`` poll at
        entry, revalidates the live note once, composes canonical ``parts``
        once, materializes and verifies the bundle bytes, then delegates index
        reconciliation to ``_reconcile_note_index_locked``. Returns ``'skipped'``,
        ``'cleared'``, or ``'processed'``. Failures propagate so callers leave a
        snapshot mismatch for the next sweep to retry (no durable pending state
        is written).
        """
        with self._note_lock(note.note_key):
            if cancel_check is not None and cancel_check():
                return "skipped"
            live = self._revalidate_live_note(note.note_key)
            if live is None:
                return "skipped"

            parts = compose_note_bundle_document(live)
            full_doc_bytes = parts.full_doc.encode("utf-8")
            note_dir, _ = materialize_note_bundle(live, self, parts=parts)
            doc_path = Path(note_dir) / "document.md"
            try:
                actual_bytes = doc_path.read_bytes()
            except OSError as exc:
                raise RuntimeError(
                    f"Note bundle document.md is unreadable for {live.note_key}: {exc}"
                ) from exc
            if actual_bytes != full_doc_bytes:
                raise RuntimeError(
                    f"Note bundle document.md bytes differ from canonical composition for {live.note_key}"
                )

            return self._reconcile_note_index_locked(live, parts, force=force)

    def sync_metadata_staleness(
        self,
        cancel_check: Callable[[], bool] | None = None,
        *,
        reconciled_note_keys_out: set[str] | None = None,
        changed_keys_out: set[str] | None = None,
    ) -> dict[str, int]:
        """Scan cached bundles and synchronize frontmatter and FTS5 for any modified in Zotero.

        Runs a batched staleness check comparing conversion_meta.db against
        zotero.sqlite. If items are stale, updates their YAML frontmatter, toc.json,
        chunks_fts Chunk 0, and Chroma metadata without re-running document converters
        or OCR engines.

        Also refreshes drifted note bundles and reconciles their note index rows.

        Args:
            cancel_check: Optional cooperative-cancel predicate forwarded to the note
                bundle sweep.
            reconciled_note_keys_out: Optional set receiving note keys whose bundle and
                index reconciliation completed successfully in the note sweep.
            changed_keys_out: Optional set receiving note keys whose raw index
                reconciliation status was ``"processed"`` in the note sweep.

        Returns:
            Summary dict containing counts of total, updated, skipped, and errored items,
            plus note bundle refresh and note index reconciliation counters.
        """
        from zocrates.rag.frontmatter_refresher import sync_stale_metadata
        md_cache = get_corpus_dir(self._zotero_data_dir)
        res = sync_stale_metadata(
            zotero_dir=self._zotero_data_dir,
            store=self.store,
            cache_dir=md_cache,
        )

        # Writer 5 counterpart of the frontmatter sweep: refresh note bundles whose
        # content, parent, or title drifted, then reconcile their search index rows.
        try:
            notes_res = self.refresh_note_bundles(
                cancel_check=cancel_check,
                reconciled_keys_out=reconciled_note_keys_out,
                changed_keys_out=changed_keys_out,
            )
        except Exception as exc:
            logger.warning("Note bundle sweep failed: %s", exc)
            notes_res = {
                "refreshed": 0,
                "skipped": 0,
                "errored": 0,
                "indexed": 0,
                "cleared": 0,
                "index_skipped": 0,
                "index_errored": 0,
            }
        res["notes_refreshed"] = notes_res["refreshed"]
        res["notes_skipped"] = notes_res["skipped"]
        res["notes_errored"] = notes_res["errored"]
        res["notes_indexed"] = notes_res["indexed"]
        res["notes_cleared"] = notes_res["cleared"]
        res["notes_index_skipped"] = notes_res["index_skipped"]
        res["notes_index_errored"] = notes_res["index_errored"]

        # Sync-time janitor: purge headless or deleted items on backend startup
        try:
            all_known = (
                set(self.processor.list_cached_keys())
                | self.processor.get_all_meta_keys()
                | self.store.get_all_item_keys()
            )
            if all_known and self.db:
                active_keys = self.db.get_active_item_keys(list(all_known))
                if not active_keys:
                    logger.warning("Skipping startup orphan purge: no active items found in database")
                else:
                    orphans = all_known - active_keys
                    if orphans:
                        logger.info("Cleaning up %d orphaned items during staleness sync...", len(orphans))
                        for o_key in orphans:
                            self.purge_item(o_key, regenerate_index=False)
                        self.processor.regenerate_root_index()
                        res["orphans_cleaned"] = len(orphans)
        except Exception as exc:
            logger.warning("Error checking orphans during staleness sync: %s", exc)

        return res

    def refresh_note_bundles(
        self,
        cancel_check: Callable[[], bool] | None = None,
        *,
        reconciled_keys_out: set[str] | None = None,
        changed_keys_out: set[str] | None = None,
    ) -> dict[str, int]:
        """Re-materialize drifted note bundles and reconcile their search index rows.

        Keeps the preliminary fail-open parent-activity filter, then per note under
        the per-note lock: revalidates live state, composes canonical parts once,
        verifies/refreshes the bundle (metadata hash/title/parent AND raw
        ``document.md`` bytes), and only after the bundle is verified calls
        ``_reconcile_note_index_locked()`` with those precomputed parts so legacy,
        stale, or partial indexes reconcile even when the bundle was already current.

        Notes whose parent item is trashed are skipped: ``get_all_notes()`` only filters
        the note's own ``deletedItems`` row, and the orphan janitor purges parent-deleted
        notes in the same sweep, so materializing them would repeat on every sweep.

        Eventual-consistency semantics: every note is reconciled from a single
        revalidated snapshot (live note revalidation, canonical composition, and
        bundle/index writes are not cross-snapshot atomic). An external Zotero edit
        landing after revalidation/composition can leave the bundle or index briefly
        stale until the next sweep, while any refresh/index failure or cancellation
        leaves the note eligible for retry.

        Args:
            cancel_check: Optional cooperative-cancel predicate polled at the loop
                top and at index-reconciliation entry.
            reconciled_keys_out: Optional set receiving note keys that were
                successfully revalidated, had their bundle verified or materialized,
                and completed index reconciliation without error. Inactive notes,
                failures, and cancellations are not recorded, leaving those notes
                eligible for retry in ``full_sync``'s standalone-note loop and the
                next sweep.
            changed_keys_out: Optional set receiving note keys whose raw index
                reconciliation status was ``"processed"``. Skipped, cleared,
                cancelled, inactive, and failed notes are not recorded.

        Returns:
            Additive counts: ``refreshed``/``skipped``/``errored`` for bundles and
            ``indexed``/``cleared``/``index_skipped``/``index_errored`` for index rows.
        """
        from zocrates.rag.document_processor import note_bundle_is_current

        counts = {
            "refreshed": 0,
            "skipped": 0,
            "errored": 0,
            "indexed": 0,
            "cleared": 0,
            "index_skipped": 0,
            "index_errored": 0,
        }
        if not self.db:
            return counts
        try:
            notes = self.db.get_all_notes()
        except Exception as exc:
            logger.warning("Note bundle sweep skipped (Zotero read failed): %s", exc)
            return counts
        if not notes:
            return counts

        parent_keys = list({n.parent_item_key for n in notes if n.parent_item_key})
        if parent_keys:
            try:
                active_parents = self.db.get_active_item_keys(parent_keys)
            except Exception as exc:
                logger.warning(
                    "Note bundle sweep parent check failed (keeping all notes): %s", exc
                )
                active_parents = set(parent_keys)
            notes = [
                n
                for n in notes
                if not n.parent_item_key or n.parent_item_key in active_parents
            ]
            if not notes:
                return counts

        cache_dir = self.processor._cache_dir

        for note in notes:
            if cancel_check is not None and cancel_check():
                break
            with self._note_lock(note.note_key):
                try:
                    live = self._revalidate_live_note(note.note_key)
                    if live is None:
                        counts["skipped"] += 1
                        counts["index_skipped"] += 1
                        continue

                    parts = compose_note_bundle_document(live)
                    full_doc_bytes = parts.full_doc.encode("utf-8")
                    doc_path = cache_dir / live.note_key / "document.md"
                    try:
                        bytes_current = doc_path.exists() and doc_path.read_bytes() == full_doc_bytes
                    except OSError:
                        bytes_current = False
                    metadata_current = note_bundle_is_current(
                        self.processor.get_metadata(live.note_key),
                        source_hash=parts.source_hash,
                        title=parts.title,
                        parent_item_key=live.parent_item_key,
                    )

                    bundle_verified = False
                    if bytes_current and metadata_current:
                        counts["skipped"] += 1
                        bundle_verified = True
                    else:
                        try:
                            materialize_note_bundle(live, self, parts=parts)
                            if not doc_path.exists() or doc_path.read_bytes() != full_doc_bytes:
                                raise RuntimeError(
                                    f"Note bundle document.md bytes differ after materialization for {live.note_key}"
                                )
                            counts["refreshed"] += 1
                            bundle_verified = True
                        except Exception as exc:
                            logger.warning(
                                "Note bundle refresh failed for %s: %s", live.note_key, exc
                            )
                            counts["errored"] += 1
                            bundle_verified = False

                    if bundle_verified:
                        try:
                            status = self._reconcile_note_index_locked(
                                live, parts, cancel_check=cancel_check
                            )
                            if status == "processed":
                                counts["indexed"] += 1
                                if changed_keys_out is not None:
                                    changed_keys_out.add(live.note_key)
                            elif status == "cleared":
                                counts["cleared"] += 1
                            else:
                                counts["index_skipped"] += 1
                            if (
                                status != "cancelled"
                                and reconciled_keys_out is not None
                            ):
                                reconciled_keys_out.add(live.note_key)
                        except Exception as exc:
                            logger.warning(
                                "Note index sync failed for %s: %s", live.note_key, exc
                            )
                            counts["index_errored"] += 1
                except Exception as exc:
                    logger.warning(
                        "Note bundle refresh failed for %s: %s", note.note_key, exc
                    )
                    counts["errored"] += 1
        return counts

    def evaluate_graph_changed_keys(
        self,
        keys: Iterable[str] | None,
        *,
        sync_bundle_files: bool = False,
        sync_ground_truth: bool = False,
    ) -> None:
        """Evaluate graph edges for changed item keys under per-key note locks.

        Keys are deduplicated and sorted for deterministic evaluation order. Empty
        or None input is a fast no-op. Per-key evaluation failures are logged and
        isolated.
        """
        if keys is None:
            return
        ordered_keys = sorted({key for key in keys if key})
        if not ordered_keys:
            return

        from zocrates.rag.graph_engine import evaluate_and_persist_edges

        for item_key in ordered_keys:
            try:
                with self._note_lock(item_key):
                    evaluate_and_persist_edges(
                        item_key,
                        self,
                        sync_bundle_files=sync_bundle_files,
                        sync_ground_truth=sync_ground_truth,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed edge evaluation for %s in full_sync tail: %s",
                    item_key,
                    exc,
                )

    async def full_sync(
        self,
        progress_callback: Callable[[dict], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict:
        """Scan every item, note, and standalone attachment in the library and ingest those not yet indexed.

        Graph relation edges are evaluated after all ingestion loops only for keys
        processed during this run (plus all live notes when any non-note key was
        processed), so no-op syncs perform zero graph query embeddings.

        The initial metadata/note sweep reconciles note bundles from a single
        revalidated snapshot per note; an external Zotero edit landing after
        revalidation/composition can be briefly stale until the next sweep, while a
        failed or cancelled note reconciliation leaves that note eligible for retry
        in the standalone-note loop below.

        Additive Phase 7 onboarding parameters (backward compatible):

        Args:
            progress_callback: Optional synchronous callback invoked at each
                item boundary with a progress dict (``stage``, ``processed``,
                ``skipped``, ``errors``, ``total``, ``current_title``,
                ``elapsed_ms``). Callback failures are logged and never abort
                the sync (fail-open).
            cancel_check: Optional cooperative-cancel predicate polled at the
                existing per-item yield points. When it returns True the sync
                finishes the current item and stops, skipping the tail
                graph-relations/orphan-purge phases. Resume semantics are
                untouched (``store.is_ingested`` keying + SHA-256 conversion
                cache).
        """
        sync_started = time.perf_counter()

        def _report_progress(stage: str, current_title: str = "") -> None:
            """Invoke the progress callback with current sync progress metrics.

            Args:
                stage: Current stage of synchronization (e.g. 'syncing', 'indexing').
                current_title: Title of the document currently being processed.
            """
            if progress_callback is None:
                return
            try:
                progress_callback({
                    "stage": stage,
                    "processed": processed,
                    "skipped": skipped,
                    "errors": errors,
                    "total": total,
                    "current_title": current_title,
                    "elapsed_ms": int((time.perf_counter() - sync_started) * 1000),
                })
            except Exception as exc:
                logger.warning("Sync progress callback failed: %s", exc)

        def _cancel_requested() -> bool:
            """Check if cooperative cancellation was requested for the sync job.

            Returns:
                True if cancellation was requested, False otherwise.
            """
            if cancel_check is None:
                return False
            try:
                return bool(cancel_check())
            except Exception as exc:
                logger.warning("Sync cancel_check failed: %s", exc)
                return False

        try:
            auto_abort_threshold = int(get_sync_auto_abort_failures(self._zotero_data_dir))
        except (ValueError, TypeError):
            auto_abort_threshold = DEFAULT_SYNC_AUTO_ABORT_FAILURES
        consecutive_failures = 0
        cancelled = False
        auto_aborted = False
        reconciled_note_keys: set[str] = set()
        changed_keys: set[str] = set()
        # Synchronize metadata for existing bundles modified in Zotero. The note
        # sweep reconciles note bundles and indexes independently first so parent
        # attachment failures and cancellation preserve note coverage; the item and
        # standalone-note loops below skip already-reconciled notes and retry only
        # notes whose sweep reconciliation failed.
        try:
            staleness_res = await asyncio.to_thread(
                self.sync_metadata_staleness,
                cancel_check=_cancel_requested,
                reconciled_note_keys_out=reconciled_note_keys,
                changed_keys_out=changed_keys,
            )
            logger.info("Metadata staleness sync in full_sync complete: %s", staleness_res)
        except Exception as exc:
            logger.warning("Error during metadata staleness sync in full_sync: %s", exc)
            staleness_res = {"updated": 0}

        if _cancel_requested():
            cancelled = True

        items = self.db.get_all_items()
        standalone_notes = self.db.get_standalone_notes()
        standalone_attachments = self.db.get_standalone_attachments()

        total = len(items) + len(standalone_notes) + len(standalone_attachments)
        processed = 0
        skipped = 0
        errors = 0
        # Emit an initial snapshot immediately so SSE subscribers get the
        # determinate total before the first (potentially multi-minute)
        # conversion finishes.
        _report_progress("starting")

        logger.info(
            "Starting full library sync: %d regular items, %d standalone notes, %d standalone attachments found.",
            len(items),
            len(standalone_notes),
            len(standalone_attachments),
        )

        # Auto-backfill missing parent_item_key values in conversion_meta.db
        all_atts = self.db.get_all_attachments()
        for att in all_atts:
            if att.parent_item_key:
                self.processor.ensure_parent_item_key(att.item_key, att.parent_item_key)

        for item in items:
            if cancelled:
                break
            try:
                result = await self._ingest_item(
                    item.item_id,
                    item.item_key,
                    item.title,
                    evaluate_edges=False,
                    skip_note_keys=reconciled_note_keys,
                    changed_keys_out=changed_keys,
                )
                if result == "processed":
                    processed += 1
                else:
                    skipped += 1
                consecutive_failures = 0
            except Exception as exc:
                logger.error(
                    "Error ingesting item %s: %s", item.item_key, exc, exc_info=True
                )
                errors += 1
                consecutive_failures += 1
            await asyncio.sleep(0)
            _report_progress("items", item.title)
            if _cancel_requested():
                cancelled = True
                break
            if auto_abort_threshold > 0 and consecutive_failures >= auto_abort_threshold:
                logger.warning(
                    "Auto-aborting full sync after %d consecutive failures (threshold: %d).",
                    consecutive_failures,
                    auto_abort_threshold,
                )
                auto_aborted = True
                break

        for note in standalone_notes:
            if cancelled:
                break
            if note.note_key in reconciled_note_keys:
                skipped += 1
                consecutive_failures = 0
            else:
                try:
                    # The graph-relations tail evaluates changed keys after all
                    # ingestion loops, so the retry pass must skip per-note evaluation.
                    result = await self._ingest_standalone_note(
                        note,
                        evaluate_edges=False,
                        changed_keys_out=changed_keys,
                    )
                    if result == "processed":
                        processed += 1
                    else:
                        skipped += 1
                    consecutive_failures = 0
                except Exception as exc:
                    logger.error(
                        "Error ingesting standalone note %s: %s", note.note_key, exc, exc_info=True
                    )
                    errors += 1
                    consecutive_failures += 1
            await asyncio.sleep(0)
            _report_progress("notes", getattr(note, "title", "") or "")
            if _cancel_requested():
                cancelled = True
                break
            if auto_abort_threshold > 0 and consecutive_failures >= auto_abort_threshold:
                logger.warning(
                    "Auto-aborting full sync after %d consecutive failures (threshold: %d).",
                    consecutive_failures,
                    auto_abort_threshold,
                )
                auto_aborted = True
                break

        for att in standalone_attachments:
            if cancelled:
                break
            try:
                result = await self._ingest_standalone_attachment(
                    att, evaluate_edges=False, changed_keys_out=changed_keys
                )
                if result == "processed":
                    processed += 1
                else:
                    skipped += 1
                consecutive_failures = 0
            except Exception as exc:
                logger.error(
                    "Error ingesting standalone attachment %s: %s", att.item_key, exc, exc_info=True
                )
                errors += 1
                consecutive_failures += 1
            await asyncio.sleep(0)
            _report_progress("attachments", getattr(att, "title", "") or "")
            if _cancel_requested():
                cancelled = True
                break
            if auto_abort_threshold > 0 and consecutive_failures >= auto_abort_threshold:
                logger.warning(
                    "Auto-aborting full sync after %d consecutive failures (threshold: %d).",
                    consecutive_failures,
                    auto_abort_threshold,
                )
                auto_aborted = True
                break

        # Pass of manual relations and shared tags synchronization
        # (skipped on cooperative cancel / auto-abort — the next successful
        # /sync executes it; plan §6.3 tail-phase semantics)
        meta_db_path = self.processor._cache_dir / "conversion_meta.db"
        if meta_db_path.exists() and not cancelled and not auto_aborted:
            try:
                def _sync_graph_relations_worker() -> None:
                    """Sync human-curated relations, shared tags, and regenerate bundle markdown."""
                    from zocrates.rag.bundle_catalog import regenerate_item_relations_md
                    from zocrates.config import get_graph_relations_config
                    from zocrates.rag.document_processor import _open_meta_db
                    from zocrates.rag.graph_engine import sync_manual_relations, sync_shared_tags

                    cfg = get_graph_relations_config(self._zotero_data_dir)
                    if not cfg.get("enabled", True):
                        return

                    with _open_meta_db(self.processor._cache_dir) as meta_conn:
                        rows = meta_conn.execute(
                            "SELECT item_key, content_type FROM conversion_meta"
                        ).fetchall()
                        content_types = {
                            r["item_key"]: r["content_type"] for r in rows
                        }

                        # Fresh-library onboarding and later paper additions: when any
                        # processed key is non-note, re-evaluate all live notes so they
                        # connect to newly added papers.
                        if any(
                            content_types.get(key) != "text/note"
                            for key in changed_keys
                        ):
                            live_note_keys: list[str] = []
                            if self.db:
                                try:
                                    live_notes = self.db.get_all_notes()
                                except Exception as exc_note:
                                    logger.warning(
                                        "Live note expansion skipped (Zotero note read failed): %s",
                                        exc_note,
                                    )
                                    live_notes = []
                                standalone_live_notes = [
                                    note
                                    for note in live_notes
                                    if note.note_key
                                    and note.parent_item_id is None
                                ]
                                child_live_notes = [
                                    note
                                    for note in live_notes
                                    if note.note_key
                                    and note.parent_item_id is not None
                                    and note.parent_item_key
                                ]
                                parent_keys = list(
                                    {
                                        note.parent_item_key
                                        for note in child_live_notes
                                    }
                                )
                                active_parents: set[str] | None = set()
                                if parent_keys:
                                    try:
                                        active_parents = self.db.get_active_item_keys(
                                            parent_keys
                                        )
                                    except Exception as exc_note:
                                        logger.warning(
                                            "Live note expansion skipped (parent activity lookup failed): %s",
                                            exc_note,
                                        )
                                        active_parents = None
                                if active_parents is not None:
                                    live_note_candidates = list(standalone_live_notes)
                                    live_note_candidates.extend(
                                        note
                                        for note in child_live_notes
                                        if note.parent_item_key in active_parents
                                    )
                                    live_note_keys = [
                                        note.note_key
                                        for note in live_note_candidates
                                        if _live_note_has_indexable_content(note)
                                    ]
                            changed_keys.update(live_note_keys)

                        self.evaluate_graph_changed_keys(
                            sorted(changed_keys),
                            sync_bundle_files=False,
                            sync_ground_truth=False,
                        )

                        n_manual = 0
                        n_tags = 0
                        if cfg.get("include_human_curated", True):
                            n_manual = sync_manual_relations(meta_conn, self._zotero_data_dir)
                        if cfg.get("include_shared_tags", True):
                            n_tags = sync_shared_tags(meta_conn, self._zotero_data_dir)

                        if cfg.get("sync_bundle_files", True):
                            for r in rows:
                                try:
                                    regenerate_item_relations_md(r["item_key"], self.processor._cache_dir)
                                except Exception as exc_inner:
                                    logger.warning(
                                        "Failed to regenerate item_relations.md for %s during full_sync: %s",
                                        r["item_key"],
                                        exc_inner,
                                    )

                await asyncio.to_thread(_sync_graph_relations_worker)
            except Exception as exc:
                logger.warning(
                    "Error syncing manual relations or shared tags in full_sync: %s",
                    exc,
                )

        # Orphan detection and cleanup (skipped on cooperative cancel /
        # auto-abort — same tail-phase semantics as above)
        orphaned_keys: set[str] = set()
        if not cancelled and not auto_aborted:
            active_keys: set[str] = set()
            for item in items:
                active_keys.add(item.item_key)
                for att in self.db.get_attachments(item.item_id):
                    active_keys.add(att.item_key)
                for note in self.db.get_notes_for_item(item.item_id):
                    active_keys.add(note.note_key)
            for note in standalone_notes:
                active_keys.add(note.note_key)
            for att in standalone_attachments:
                active_keys.add(att.item_key)

            all_known_keys = (
                set(self.processor.list_cached_keys())
                | self.processor.get_all_meta_keys()
                | self.store.get_all_item_keys()
            )
            if not active_keys:
                logger.warning("Skipping full sync orphan purge: no active items found in database")
            else:
                orphaned_keys = all_known_keys - active_keys

            if orphaned_keys:
                logger.info("Cleaning up %d orphaned cached items...", len(orphaned_keys))
                for o_key in orphaned_keys:
                    self.purge_item(o_key, regenerate_index=False)

        summary = {
            "total": total,
            "processed": processed,
            "skipped": skipped,
            "errors": errors,
            "orphans_cleaned": len(orphaned_keys),
            "metadata_refreshed": staleness_res.get("updated", 0),
            "cancelled": cancelled,
            "auto_aborted": auto_aborted,
        }
        self.processor.regenerate_root_index()
        logger.info("Full sync complete: %s", summary)
        return summary

    async def ingest_items(self, item_ids: list[int]) -> dict:
        """Force-ingest a list of item, note, or attachment IDs (e.g. newly added by Zotero)."""
        items = self.db.get_items_by_ids(item_ids)
        processed = 0
        errors = 0

        for item in items:
            try:
                if item.item_type == "note":
                    note = self.db.get_note_by_id(item.item_id)
                    if note and self.db.is_item_active(note.note_key):
                        note_result = await self._ingest_standalone_note(note, force=True)
                        if note_result == "processed":
                            processed += 1
                elif item.item_type == "attachment":
                    att = self.db.get_attachment_by_id(item.item_id)
                    if att:
                        await self._ingest_standalone_attachment(att, force=True)
                        processed += 1
                else:
                    await self._ingest_item(
                        item.item_id, item.item_key, item.title, force=True
                    )
                    processed += 1
            except Exception as exc:
                logger.error(
                    "Error ingesting item %s: %s", item.item_key, exc, exc_info=True
                )
                errors += 1
            await asyncio.sleep(0)

        summary = {"requested": len(item_ids), "processed": processed, "errors": errors}
        self.processor.regenerate_root_index()
        return summary

    # ---- private -----------------------------------------------------------

    async def _ingest_item(
        self,
        item_id: int,
        item_key: str,
        document_title: str,
        force: bool = False,
        evaluate_edges: bool = True,
        *,
        skip_note_keys: set[str] | None = None,
        changed_keys_out: set[str] | None = None,
    ) -> str:
        """Convert and index one Zotero item along with its attached child notes."""
        attachments = self.db.get_attachments(item_id)
        child_notes = self.db.get_notes_for_item(item_id)
        parent_item = self.db.get_item(item_id)

        loop = asyncio.get_event_loop()
        item_processed = False

        # 1. Ingest paper PDF/HTML/all attachments present
        valid_attachments = [a for a in attachments if a.path and a.path.exists()]
        if valid_attachments:
            p_type = parent_item.item_type if parent_item else None
            p_title = parent_item.title if parent_item else document_title
            p_colls = parent_item.collections if parent_item else None
            p_authors = parent_item.creators if parent_item else None
            p_year = parent_item.year if parent_item else None
            p_pub = parent_item.publication if parent_item else None
            p_doi = parent_item.doi if parent_item else None
            p_url = parent_item.url if parent_item else None
            p_abstract = parent_item.abstract if parent_item else None

            for attachment in valid_attachments:

                if not force and self.store.is_ingested(attachment.item_key):
                    if item_key:
                        self.processor.ensure_parent_item_key(attachment.item_key, item_key)
                        supersede_metadata_bundle_if_needed(item_key, self)
                    # Lazy backfill ToC files if missing from existing cached bundle
                    bundle_dir = self.processor._cache_dir / attachment.item_key
                    if bundle_dir.exists() and (bundle_dir / "document.md").exists():
                        if not (bundle_dir / "toc.json").exists() or not (bundle_dir / "toc.md").exists():
                            try:
                                from zocrates.rag.bundle_catalog import generate_item_index_md
                                from zocrates.rag.toc_generator import generate_toc, save_toc_files

                                doc_text = (bundle_dir / "document.md").read_text(encoding="utf-8")
                                meta = self.processor.get_metadata(attachment.item_key)
                                abs_text = (meta.get("abstract") if meta else None) or p_abstract
                                abs_src = (meta.get("abstract_source") if meta else None) or ("zotero" if p_abstract else "extractive")
                                t_json, t_md = generate_toc(
                                    doc_text,
                                    title=p_title,
                                    abstract=abs_text,
                                    abstract_source=abs_src,
                                    item_key=attachment.item_key,
                                    parent_item_key=attachment.parent_item_key,
                                )
                                save_toc_files(bundle_dir, t_json, t_md)

                                # Persist abstract to conversion_meta if missing or backfilled
                                if abs_text and meta and (not meta.get("abstract") or not meta.get("abstract_source")):
                                    self.processor.update_abstract(attachment.item_key, abs_text, abs_src)

                                # Refresh index.md catalog
                                conv_id = meta.get("converter_id", "markitdown") if meta else "markitdown"
                                conv_ver = meta.get("converter_version", "1.0") if meta else "1.0"
                                generate_item_index_md(
                                    item_dir=bundle_dir,
                                    item_key=attachment.item_key,
                                    title=p_title,
                                    converter_id=conv_id,
                                    converter_version=conv_ver,
                                )
                            except Exception as exc:
                                logger.warning("Lazy ToC generation failed for %s: %s", attachment.item_key, exc)
                    continue

                markdown = await loop.run_in_executor(
                    None,
                    lambda att=attachment, pt=p_type, ti=p_title, co=p_colls, pk=item_key, auth=p_authors, yr=p_year, pub=p_pub, doi=p_doi, url=p_url, ab=p_abstract: (
                        self.processor.get_or_convert(
                            att.item_key,
                            att.path,
                            att.content_type,
                            parent_item_type=pt,
                            title=ti,
                            collections=co,
                            parent_item_key=pk,
                            authors=auth,
                            year=yr,
                            publication=pub,
                            doi=doi,
                            url=url,
                            abstract=ab,
                            update_root_index=False,
                        )
                    ),
                )
                if markdown and markdown.strip():
                    try:
                        from zocrates.rag.vlm_captioner import enrich_document_bundle

                        bundle_dir = self.processor._cache_dir / attachment.item_key
                        enriched = await loop.run_in_executor(
                            None,
                            enrich_document_bundle,
                            bundle_dir,
                            self._zotero_data_dir,
                        )
                        if enriched:
                            markdown = enriched
                    except Exception as exc:
                        logger.warning(
                            "VLM figure enrichment failed for %s: %s; proceeding with base markdown",
                            attachment.item_key,
                            exc,
                        )

                    # Update ToC on final post-enrichment markdown
                    try:
                        from zocrates.rag.toc_generator import generate_toc, save_toc_files

                        bundle_dir = self.processor._cache_dir / attachment.item_key
                        meta = self.processor.get_metadata(attachment.item_key)
                        abs_text = (meta.get("abstract") if meta else None) or p_abstract
                        abs_src = (meta.get("abstract_source") if meta else None) or ("zotero" if p_abstract else "extractive")
                        t_json, t_md = generate_toc(
                            markdown,
                            title=p_title,
                            abstract=abs_text,
                            abstract_source=abs_src,
                            item_key=attachment.item_key,
                            parent_item_key=attachment.parent_item_key,
                        )
                        save_toc_files(bundle_dir, t_json, t_md)
                    except Exception as exc:
                        logger.warning(
                            "Post-enrichment ToC generation failed for %s: %s",
                            attachment.item_key,
                            exc,
                        )

                    chunks = chunk_markdown(
                        markdown,
                        max_chars=CHUNK_MAX_CHARS,
                        overlap_chars=CHUNK_OVERLAP_CHARS,
                        document_title=document_title,
                    )
                    if chunks:
                        await loop.run_in_executor(
                            None,
                            self.store.ingest_document,
                            attachment.item_key,
                            item_id,
                            chunks,
                            {
                                "content_type": attachment.content_type,
                                "parent_item_key": item_key,
                                "parent_item_id": item_id,
                                "has_notes": bool(child_notes),
                            },
                        )
                        self.processor.update_indexed_at(attachment.item_key)
                        if changed_keys_out is not None:
                            changed_keys_out.add(attachment.item_key)
                        if item_key:
                            supersede_metadata_bundle_if_needed(item_key, self)
                        item_processed = True

                        if evaluate_edges:
                            try:
                                from zocrates.rag.graph_engine import evaluate_and_persist_edges

                                await loop.run_in_executor(
                                    None,
                                    evaluate_and_persist_edges,
                                    attachment.item_key,
                                    self,
                                    True,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Edge evaluation failed for %s: %s",
                                    attachment.item_key,
                                    exc,
                                )
        elif len(valid_attachments) == 0:
            is_valid_item = (
                parent_item
                and parent_item.item_type not in {"attachment", "note", "annotation"}
                and not self.processor.has_child_attachments(item_key)
            )
            if is_valid_item:
                from zocrates.rag.document_processor import (
                    compute_item_content_hash,
                    materialize_item_metadata_bundle,
                )

                curr_hash = compute_item_content_hash(parent_item)
                bundle_dir = self.processor._cache_dir / item_key
                meta = self.processor.get_metadata(item_key)

                metadata_already_fresh = False
                if not force and (bundle_dir / "document.md").exists() and meta:
                    if (
                        meta.get("source_hash") == curr_hash
                        and meta.get("indexed_at")
                        and self.store.is_ingested(item_key)
                    ):
                        metadata_already_fresh = True

                if not metadata_already_fresh:
                    await loop.run_in_executor(
                        None,
                        lambda p=parent_item, f=force: materialize_item_metadata_bundle(
                            p, self, force=f
                        ),
                    )
                    full_doc = (bundle_dir / "document.md").read_text(encoding="utf-8")
                    meta_after = self.processor.get_metadata(item_key)
                    effective_title = (
                        (meta_after.get("title") if meta_after else None)
                        or (parent_item.title or "").strip()
                        or f"Untitled Item ({item_key})"
                    )
                    chunks = chunk_markdown(
                        full_doc,
                        max_chars=CHUNK_MAX_CHARS,
                        overlap_chars=CHUNK_OVERLAP_CHARS,
                        document_title=effective_title,
                    )
                    has_substantive_abstract = bool(
                        meta_after
                        and meta_after.get("abstract")
                        and meta_after.get("abstract_source") != "none"
                    )
                    if not has_substantive_abstract:
                        for c in chunks:
                            if c.chunk_type != "frontmatter":
                                c.chunk_type = "metadata"

                    if chunks:
                        await loop.run_in_executor(
                            None,
                            self.store.ingest_document,
                            item_key,
                            item_id,
                            chunks,
                            {
                                "content_type": "text/zotero-metadata",
                                "parent_item_key": None,
                                "parent_item_id": item_id,
                                "has_notes": bool(child_notes),
                            },
                        )
                        self.processor.update_indexed_at(item_key)
                        if changed_keys_out is not None:
                            changed_keys_out.add(item_key)
                        item_processed = True

                        if evaluate_edges:
                            try:
                                from zocrates.rag.graph_engine import evaluate_and_persist_edges

                                await loop.run_in_executor(
                                    None,
                                    evaluate_and_persist_edges,
                                    item_key,
                                    self,
                                    True,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Edge evaluation failed for metadata item %s: %s",
                                    item_key,
                                    exc,
                                )
            elif not child_notes:
                return "skipped"

        # 2. Ingest each attached child note under its own note_key
        notes_processed = False
        for n in child_notes:
            if skip_note_keys and n.note_key in skip_note_keys:
                continue
            try:
                note_result = await self._ingest_note(
                    n,
                    force=force,
                    evaluate_edges=evaluate_edges,
                    changed_keys_out=changed_keys_out,
                )
                if note_result == "processed":
                    notes_processed = True
            except Exception as exc:
                logger.warning(
                    "Note ingest failed for %s: %s",
                    n.note_key,
                    exc,
                )

        if item_processed or notes_processed:
            gc.collect()
            return "processed"
        return "skipped"

    async def _ingest_note(
        self,
        note: ZoteroNote,
        *,
        force: bool = False,
        evaluate_edges: bool = True,
        changed_keys_out: set[str] | None = None,
    ) -> str:
        """Canonical async note entry: offload locked bundle+index reconciliation.

        Returns ``"processed"`` for rebuilt/cleared note rows and ``"skipped"``
        for no-op/inactive notes.
        """
        loop = asyncio.get_event_loop()

        def _work() -> str:
            with self._note_lock(note.note_key):
                status = self._sync_note_index(note, force=force)
                if status == "processed" and changed_keys_out is not None:
                    changed_keys_out.add(note.note_key)
                if evaluate_edges and status == "processed":
                    try:
                        from zocrates.rag.graph_engine import evaluate_and_persist_edges

                        evaluate_and_persist_edges(note.note_key, self, True)
                    except Exception as exc:
                        logger.warning(
                            "Edge evaluation failed for note %s: %s",
                            note.note_key,
                            exc,
                        )
                return status

        raw_status = await loop.run_in_executor(None, _work)
        if raw_status in ("processed", "cleared"):
            return "processed"
        return "skipped"

    async def _ingest_standalone_note(
        self,
        note: ZoteroNote,
        force: bool = False,
        *,
        evaluate_edges: bool = True,
        changed_keys_out: set[str] | None = None,
    ) -> str:
        """Convert and index a standalone or parent-detached Zotero note."""
        result = await self._ingest_note(
            note,
            force=force,
            evaluate_edges=evaluate_edges,
            changed_keys_out=changed_keys_out,
        )
        if result == "processed":
            gc.collect()
        return result

    async def _ingest_standalone_attachment(
        self,
        attachment: ZoteroAttachment,
        force: bool = False,
        *,
        evaluate_edges: bool = True,
        changed_keys_out: set[str] | None = None,
    ) -> str:
        """Convert and index a standalone file attachment (no parent item)."""
        parent_item = None
        if attachment.parent_item_id:
            parent_item = self.db.get_item(attachment.parent_item_id)
        elif attachment.parent_item_key:
            parent_item = self.db.get_item_by_key(attachment.parent_item_key)
        p_abstract = parent_item.abstract if parent_item else None

        if not force and self.store.is_ingested(attachment.item_key):
            bundle_dir = self.processor._cache_dir / attachment.item_key
            if bundle_dir.exists() and (bundle_dir / "document.md").exists():
                if not (bundle_dir / "toc.json").exists() or not (bundle_dir / "toc.md").exists():
                    try:
                        from zocrates.rag.bundle_catalog import generate_item_index_md
                        from zocrates.rag.toc_generator import generate_toc, save_toc_files

                        doc_text = (bundle_dir / "document.md").read_text(encoding="utf-8")
                        meta = self.processor.get_metadata(attachment.item_key)
                        abs_text = (meta.get("abstract") if meta else None) or p_abstract
                        abs_src = (meta.get("abstract_source") if meta else None) or ("zotero" if p_abstract else "extractive")
                        title = (parent_item.title if parent_item and parent_item.title else None) or (
                            attachment.path.stem.replace("_", " ").strip() if attachment.path else "Standalone Document"
                        )
                        t_json, t_md = generate_toc(
                            doc_text,
                            title=title,
                            abstract=abs_text,
                            abstract_source=abs_src,
                            item_key=attachment.item_key,
                            parent_item_key=attachment.parent_item_key,
                        )
                        save_toc_files(bundle_dir, t_json, t_md)

                        # Persist abstract to conversion_meta if missing or backfilled
                        if abs_text and meta and (not meta.get("abstract") or not meta.get("abstract_source")):
                            self.processor.update_abstract(attachment.item_key, abs_text, abs_src)

                        # Refresh index.md catalog
                        conv_id = meta.get("converter_id", "markitdown") if meta else "markitdown"
                        conv_ver = meta.get("converter_version", "1.0") if meta else "1.0"
                        generate_item_index_md(
                            item_dir=bundle_dir,
                            item_key=attachment.item_key,
                            title=title,
                            converter_id=conv_id,
                            converter_version=conv_ver,
                        )
                    except Exception as exc:
                        logger.warning("Lazy ToC generation failed for standalone %s: %s", attachment.item_key, exc)
            return "skipped"

        if not attachment.path or not attachment.path.exists():
            return "skipped"

        title = (parent_item.title if parent_item and parent_item.title else None) or (
            attachment.path.stem.replace("_", " ").strip() or "Standalone Document"
        )

        loop = asyncio.get_event_loop()
        markdown = await loop.run_in_executor(
            None,
            lambda att=attachment, ti=title, ab=p_abstract: (
                self.processor.get_or_convert(
                    att.item_key,
                    att.path,
                    att.content_type,
                    title=ti,
                    parent_item_key=att.parent_item_key,
                    abstract=ab,
                )
            ),
        )
        if not markdown or not markdown.strip():
            return "skipped"

        try:
            from zocrates.rag.vlm_captioner import enrich_document_bundle

            bundle_dir = self.processor._cache_dir / attachment.item_key
            enriched = await loop.run_in_executor(
                None,
                enrich_document_bundle,
                bundle_dir,
                self._zotero_data_dir,
            )
            if enriched:
                markdown = enriched
        except Exception as exc:
            logger.warning(
                "VLM figure enrichment failed for %s: %s; proceeding with base markdown",
                attachment.item_key,
                exc,
            )

        # Update ToC on final post-enrichment markdown
        try:
            from zocrates.rag.toc_generator import generate_toc, save_toc_files

            bundle_dir = self.processor._cache_dir / attachment.item_key
            meta = self.processor.get_metadata(attachment.item_key)
            abs_text = (meta.get("abstract") if meta else None) or p_abstract
            abs_src = (meta.get("abstract_source") if meta else None) or ("zotero" if p_abstract else "extractive")
            t_json, t_md = generate_toc(
                markdown,
                title=title,
                abstract=abs_text,
                abstract_source=abs_src,
                item_key=attachment.item_key,
                parent_item_key=attachment.parent_item_key,
            )
            save_toc_files(bundle_dir, t_json, t_md)
        except Exception as exc:
            logger.warning(
                "Post-enrichment ToC generation failed for standalone %s: %s",
                attachment.item_key,
                exc,
            )

        chunks = chunk_markdown(
            markdown,
            max_chars=CHUNK_MAX_CHARS,
            overlap_chars=CHUNK_OVERLAP_CHARS,
            document_title=title,
        )
        if not chunks:
            return "skipped"

        await loop.run_in_executor(
            None,
            self.store.ingest_document,
            attachment.item_key,
            attachment.item_id,
            chunks,
            {
                "content_type": attachment.content_type,
                "is_standalone": True,
                "document_title": title,
            },
        )

        if changed_keys_out is not None:
            changed_keys_out.add(attachment.item_key)

        if attachment.parent_item_key:
            supersede_metadata_bundle_if_needed(attachment.parent_item_key, self)

        if evaluate_edges:
            try:
                from zocrates.rag.graph_engine import evaluate_and_persist_edges

                await loop.run_in_executor(
                    None,
                    evaluate_and_persist_edges,
                    attachment.item_key,
                    self,
                    True,
                )
            except Exception as exc:
                logger.warning(
                    "Edge evaluation failed for standalone attachment %s: %s",
                    attachment.item_key,
                    exc,
                )

        return "processed"

    async def sync_item(
        self,
        item_id_or_key: int | str | None = None,
        item_key: str | None = None,
        document_title: str = "",
        force: bool = False,
    ) -> str:
        """Sync a single item, note, or attachment by ID or key."""
        target_key: str | None = item_key
        target_id: int | None = None

        if isinstance(item_id_or_key, str):
            target_key = item_id_or_key
        elif isinstance(item_id_or_key, int):
            target_id = item_id_or_key

        if target_id is None and target_key is not None:
            item = self.db.get_item_by_key(target_key)
            if item and item.item_type not in ("attachment", "note", "annotation"):
                return await self._ingest_item(item.item_id, item.item_key, item.title, force=force)
            # Notes must be resolved before attachments: get_attachment_by_key also
            # matches child attachments by parent key, which would otherwise shadow
            # a note that owns child attachments (e.g. embedded images).
            note = self.db.get_note_by_key(target_key)
            if note and self.db.is_item_active(note.note_key):
                return await self._ingest_standalone_note(note, force=force)
            att = self.db.get_attachment_by_key(target_key)
            if att:
                return await self._ingest_standalone_attachment(att, force=force)
            return "skipped"

        if target_id is not None:
            item = self.db.get_item(target_id)
            if item and item.item_type not in ("attachment", "note", "annotation"):
                return await self._ingest_item(item.item_id, item.item_key, item.title, force=force)
            note = self.db.get_note_by_id(target_id)
            if note and self.db.is_item_active(note.note_key):
                return await self._ingest_standalone_note(note, force=force)
            att = self.db.get_attachment_by_id(target_id)
            if att:
                return await self._ingest_standalone_attachment(att, force=force)

        return "skipped"

    def close(self) -> None:
        """Tear down resources held by this syncer instance."""
        logger.info("Closing LibrarySyncer and releasing resources.")
        try:
            if hasattr(self, 'store') and hasattr(self.store, 'close'):
                self.store.close()
            elif hasattr(self, 'store') and hasattr(self.store, '_client'):
                # PersistentClient doesn't require explicit close, but we clear references
                del self.store._client
        except Exception as exc:
            logger.warning("Error during LibrarySyncer teardown: %s", exc)
