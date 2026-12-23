"""Focused tests for incremental graph evaluation during full_sync().

Covers changed-key collection, post-loop batch evaluation, live-note expansion,
failure/cancellation semantics, helper lock isolation, additive recompute
retention, and direct-path regressions.
"""

import copy
import json
import logging
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from zocrates.config import get_auth_token
from zocrates.fast_api_app import app
from zocrates.rag.document_processor import DocumentProcessor, _open_meta_db
from zocrates.rag.library_syncer import (
    LibrarySyncer,
    build_expected_note_index_record,
)
from zocrates.rag.vector_store import SearchResult, VectorStore
from zocrates.rag.zotero_db import ZoteroDB
from tests.unit.test_note_bundle_startup_sweep import _init_mock_zotero_db, _mark_deleted
from tests.unit.test_note_reindex_on_edit import _add_note, _add_parent


# ---------------------------------------------------------------------------
# Test helpers and fakes
# ---------------------------------------------------------------------------


class FakeSyncStore:
    """In-memory store supporting note snapshots, document ingestion, and search."""

    def __init__(self) -> None:
        self.ingested: set[str] = set()
        self.note_snapshots: dict[str, dict] = {}
        self.ingest_doc_calls: list[tuple] = []
        self.ingest_note_calls: list[tuple] = []
        self.delete_calls: list[str] = []
        self.search_calls: list[dict] = []
        self.events: list[tuple] = []
        self.search_handler = None
        self.lock = threading.Lock()

    def is_ingested(self, item_key: str) -> bool:
        return item_key in self.ingested or item_key in self.note_snapshots

    def ingest_document(self, item_key, item_id, chunks, extra_metadata=None):
        with self.lock:
            self.ingest_doc_calls.append((item_key, item_id, chunks, extra_metadata))
            self.ingested.add(item_key)
            self.events.append(("ingest_document", item_key))

    def ingest_note_document(self, item_key, item_id, chunks, extra_metadata=None):
        with self.lock:
            self.ingest_note_calls.append((item_key, item_id, chunks, extra_metadata))
            expected = build_expected_note_index_record(
                item_key, item_id, chunks, extra_metadata or {}
            )
            self.note_snapshots[item_key] = {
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
            self.ingested.add(item_key)
            self.events.append(("ingest_note_document", item_key))

    def get_note_index_snapshot(self, item_key: str) -> dict:
        return copy.deepcopy(
            self.note_snapshots.get(
                item_key,
                {"chroma_rows": [], "chunk_meta_rows": {}, "fts_rows": []},
            )
        )

    def delete_document(self, item_key: str) -> None:
        with self.lock:
            self.delete_calls.append(item_key)
            self.note_snapshots.pop(item_key, None)
            self.ingested.discard(item_key)

    def get_all_item_keys(self) -> set[str]:
        return set(self.note_snapshots) | set(self.ingested)

    def search(self, query, top_k=50, final_k=50, chunk_type_filter=None):
        with self.lock:
            self.events.append(("search", query))
            self.search_calls.append(
                {
                    "query": query,
                    "top_k": top_k,
                    "final_k": final_k,
                    "chunk_type_filter": chunk_type_filter,
                    "corpus_keys": set(self.ingested) | set(self.note_snapshots),
                }
            )
            corpus = set(self.ingested) | set(self.note_snapshots)
        if self.search_handler is not None:
            return self.search_handler(query, corpus)
        return []


class _KeywordAsymmetricEmbedder:
    """Deterministic embedder mapping keyword groups onto orthogonal axes."""

    _model_name = "graph-incremental-test"
    dimension = 4

    def __init__(self) -> None:
        self.calls = 0
        self.embedded_texts = 0
        self.texts: list[str] = []

    def __call__(self, texts, **kwargs):
        self.calls += 1
        self.embedded_texts += len(texts)
        self.texts.extend(str(text) for text in texts)
        embeddings = []
        for text in texts:
            lowered = str(text).lower()
            if "quantum" in lowered:
                embeddings.append([1.0, 0.0, 0.0, 0.0])
            elif "protein" in lowered:
                embeddings.append([0.0, 1.0, 0.0, 0.0])
            else:
                embeddings.append([0.0, 0.0, 1.0, 0.0])
        return embeddings


@pytest.fixture(autouse=True)
def _isolate_external_side_effects(monkeypatch):
    """Keep full_sync tests hermetic from frontmatter writes and VLM calls."""
    monkeypatch.setattr(
        "zocrates.rag.frontmatter_refresher.sync_stale_metadata",
        lambda **kwargs: {"total": 0, "updated": 0, "skipped": 0, "errored": 0},
    )
    monkeypatch.setattr(
        "zocrates.rag.vlm_captioner.enrich_document_bundle", lambda *args, **kwargs: None
    )


def _build_syncer(tmp_path: Path):
    zotero_dir = tmp_path / "zotero"
    zotero_dir.mkdir(parents=True, exist_ok=True)
    storage_dir = zotero_dir / "storage"
    storage_dir.mkdir(exist_ok=True)
    sqlite_path = zotero_dir / "zotero.sqlite"
    _init_mock_zotero_db(sqlite_path)
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS itemRelations "
            "(itemID INTEGER, predicateID INTEGER DEFAULT 1, object TEXT)"
        )
        conn.commit()

    cache_dir = zotero_dir / "zocrates-data" / "corpus"
    cache_dir.mkdir(parents=True, exist_ok=True)

    syncer = LibrarySyncer.__new__(LibrarySyncer)
    syncer._zotero_data_dir = zotero_dir
    syncer.db = ZoteroDB(sqlite_path, storage_dir)
    syncer.processor = DocumentProcessor(cache_dir)
    syncer.store = FakeSyncStore()
    return syncer, syncer.store, cache_dir, sqlite_path, zotero_dir


def _add_metadata_item(
    sqlite_path: Path,
    item_id: int,
    key: str,
    title: str,
    abstract: str,
) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 1, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT OR IGNORE INTO fields (fieldID, fieldName) VALUES (1, 'title')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO fields (fieldID, fieldName) VALUES (2, 'abstractNote')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)",
            (item_id, title),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 1, ?)",
            (item_id, item_id),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemDataValues (valueID, value) VALUES (?, ?)",
            (item_id + 100_000, abstract),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemData (itemID, fieldID, valueID) VALUES (?, 2, ?)",
            (item_id, item_id + 100_000),
        )
        conn.commit()


def _add_attachment_with_file(
    zotero_dir: Path,
    sqlite_path: Path,
    item_id: int,
    attachment_key: str,
    *,
    parent_item_id: int | None,
    content_type: str = "application/pdf",
    filename: str = "paper.pdf",
) -> Path:
    attachment_dir = zotero_dir / "storage" / attachment_key
    attachment_dir.mkdir(parents=True, exist_ok=True)
    file_path = attachment_dir / filename
    file_path.write_bytes(b"%PDF-1.4 fake")
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 2, ?)",
            (item_id, attachment_key),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemAttachments "
            "(itemID, parentItemID, contentType, path) VALUES (?, ?, ?, ?)",
            (item_id, parent_item_id, content_type, f"storage:{filename}"),
        )
        conn.commit()
    return file_path


def _seed_cached_document(
    cache_dir: Path,
    store: FakeSyncStore,
    item_key: str,
    *,
    content_type: str,
    title: str,
    parent_item_key: str | None = None,
    abstract: str = "Existing substantive abstract about cache seeds.",
    indexed_at: str = "2026-01-01T00:00:00+00:00",
) -> None:
    bundle = cache_dir / item_key
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "document.md").write_text(
        f"---\ntitle: {title}\n---\n# {title}\n\nBody text for {item_key}.",
        encoding="utf-8",
    )
    (bundle / "toc.json").write_text("{}", encoding="utf-8")
    (bundle / "toc.md").write_text("# ToC\n", encoding="utf-8")
    (bundle / "index.md").write_text("# Index\n", encoding="utf-8")
    (bundle / "item_relations.md").write_text("", encoding="utf-8")
    with _open_meta_db(cache_dir) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO conversion_meta (
                item_key, parent_item_key, title, converter_id, converter_version,
                source_path, content_type, converted_at, indexed_at, source_hash,
                char_count, abstract, abstract_source, keywords
            ) VALUES (?, ?, ?, 'markitdown', '1.0', ?, ?, 'now', ?, ?, 100, ?, 'zotero', '["alpha","beta"]')
            """,
            (
                item_key,
                parent_item_key,
                title,
                f"storage/{item_key}/doc",
                content_type,
                indexed_at,
                f"hash-{item_key}",
                abstract,
            ),
        )
    store.ingested.add(item_key)


def _preseed_conversion_keywords(
    cache_dir: Path, item_key: str, keywords: list[str]
) -> None:
    """Pre-seed conversion_meta keywords preserved by the fake converter's _save_to_cache."""
    with _open_meta_db(cache_dir) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO conversion_meta (
                item_key, parent_item_key, title, converter_id, converter_version,
                source_path, content_type, converted_at, source_hash, char_count, keywords
            ) VALUES (?, NULL, '', 'markitdown', '1.0', ?, 'application/pdf', 'now', ?, 0, ?)
            """,
            (item_key, f"storage/{item_key}/doc", f"old-hash-{item_key}", json.dumps(keywords)),
        )


def _install_fake_converter(syncer: LibrarySyncer, markdown_map: dict[str, str] | None = None):
    """Replace get_or_convert with a deterministic local bundle writer."""

    def _get_or_convert(item_key, source_path, content_type, **kwargs):
        md = (markdown_map or {}).get(
            item_key,
            "# Document\n\nSubstantive body text with unique words alpha beta gamma delta.",
        )
        if md is None:
            return None
        return syncer.processor._save_to_cache(
            item_key,
            source_path,
            content_type,
            f"hash-{item_key}",
            md,
            "markitdown",
            "1.0",
            parent_item_type=kwargs.get("parent_item_type"),
            title=kwargs.get("title"),
            collections=kwargs.get("collections"),
            parent_item_key=kwargs.get("parent_item_key"),
            authors=kwargs.get("authors"),
            year=kwargs.get("year"),
            publication=kwargs.get("publication"),
            doi=kwargs.get("doi"),
            url=kwargs.get("url"),
            abstract=kwargs.get("abstract"),
            abstract_source="zotero" if kwargs.get("abstract") else None,
            update_root_index=False,
        )

    syncer.processor.get_or_convert = _get_or_convert


def _config_graph(monkeypatch, **overrides):
    cfg = {
        "enabled": True,
        "strategy": "hybrid_corroborated",
        "candidate_pool_size": 50,
        "min_hybrid_score": 0.015,
        "score_tau": 0.10,
        "include_human_curated": False,
        "include_shared_tags": False,
        "sync_bundle_files": False,
        "min_shared_tags": 2,
        "shared_tags_score": 0.70,
        "include_automatic_tags_in_shared_tags": True,
    }
    cfg.update(overrides)
    monkeypatch.setattr(
        "zocrates.config.get_graph_relations_config", lambda *args, **kwargs: cfg
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.get_graph_relations_config",
        lambda *args, **kwargs: cfg,
    )
    return cfg


def _record_evaluations(monkeypatch, *, side_effect=None):
    calls: list[tuple[str, tuple, dict]] = []

    def _fake_evaluate(item_key, syncer_arg, *args, **kwargs):
        calls.append((item_key, args, kwargs))
        if side_effect is not None:
            side_effect(item_key, syncer_arg, *args, **kwargs)
        return []

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _fake_evaluate
    )
    return calls


def _search_all_other_keys(score: float = 0.04):
    """Return a hybrid SearchResult for every key currently in the corpus."""

    def _handler(query, corpus):
        return [
            SearchResult(
                chunk_text=f"matching corpus passage from {key}",
                item_key=key,
                item_id=1,
                heading_path=[],
                chunk_index=1,
                score=score,
                raw_semantic_score=0.70,
                retrieval_method="hybrid",
                chunk_type="text",
            )
            for key in sorted(corpus)
        ]

    return _handler


# ---------------------------------------------------------------------------
# No-op full_sync is embedding-free
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_noop_makes_zero_graph_evaluations(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "PAPER1", "Paper One")
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        2,
        "ATT_PDF",
        parent_item_id=1,
        content_type="application/pdf",
    )
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        3,
        "ATT_HTML",
        parent_item_id=None,
        content_type="text/html",
        filename="page.html",
    )
    _add_note(sqlite_path, 10, "NOTE1", "Note One", "<p>Standalone stable note phrase.</p>")

    assert syncer.refresh_note_bundles()["indexed"] == 1
    _seed_cached_document(
        cache_dir,
        store,
        "ATT_PDF",
        content_type="application/pdf",
        title="Paper One",
        parent_item_key="PAPER1",
    )
    _seed_cached_document(
        cache_dir,
        store,
        "ATT_HTML",
        content_type="text/html",
        title="Standalone HTML",
    )
    store.events.clear()

    _config_graph(
        monkeypatch,
        enabled=True,
        include_human_curated=True,
        include_shared_tags=True,
        sync_bundle_files=True,
    )
    eval_calls = _record_evaluations(monkeypatch)
    manual_calls = []
    tag_calls = []
    regen_calls = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_manual_relations",
        lambda *args, **kwargs: manual_calls.append((args, kwargs)) or 0,
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_shared_tags",
        lambda *args, **kwargs: tag_calls.append((args, kwargs)) or 0,
    )
    monkeypatch.setattr(
        "zocrates.rag.bundle_catalog.regenerate_item_relations_md",
        lambda item_key, cache_dir_arg=None, **kwargs: regen_calls.append(item_key),
    )

    summary = await syncer.full_sync()

    assert eval_calls == []
    assert store.search_calls == []
    assert len(manual_calls) == 1
    assert len(tag_calls) == 1
    assert set(regen_calls) == {"ATT_PDF", "ATT_HTML", "NOTE1"}
    assert summary["processed"] == 0
    assert set(summary) == {
        "total",
        "processed",
        "skipped",
        "errors",
        "orphans_cleaned",
        "metadata_refreshed",
        "cancelled",
        "auto_aborted",
    }


# ---------------------------------------------------------------------------
# Changed attachment evaluated once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_evaluates_only_changed_attachment(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "PAPER_OLD", "Old Paper")
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        2,
        "ATT_OLD",
        parent_item_id=1,
    )
    _seed_cached_document(
        cache_dir,
        store,
        "ATT_OLD",
        content_type="application/pdf",
        title="Old Paper",
        parent_item_key="PAPER_OLD",
    )
    _add_parent(sqlite_path, 2, "PAPER_NEW", "New Paper")
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        3,
        "ATT_NEW",
        parent_item_id=2,
    )
    _install_fake_converter(syncer)
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["processed"] == 1
    assert [call[0] for call in eval_calls] == ["ATT_NEW"]
    assert [call[0] for call in store.ingest_doc_calls] == ["ATT_NEW"]


# ---------------------------------------------------------------------------
# Standalone attachment single evaluation + direct default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_standalone_attachment_single_eval_and_direct_default(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        10,
        "ST_ATT",
        parent_item_id=None,
    )
    _install_fake_converter(syncer)
    _config_graph(monkeypatch)
    from zocrates.rag.graph_engine import evaluate_and_persist_edges as real_evaluate

    eval_calls = _record_evaluations(monkeypatch)

    seen_ingest_calls: list[tuple[str, bool, object]] = []
    original = syncer._ingest_standalone_attachment

    async def _spy(attachment, force=False, *, evaluate_edges=True, changed_keys_out=None):
        seen_ingest_calls.append((attachment.item_key, evaluate_edges, changed_keys_out))
        return await original(
            attachment,
            force=force,
            evaluate_edges=evaluate_edges,
            changed_keys_out=changed_keys_out,
        )

    monkeypatch.setattr(syncer, "_ingest_standalone_attachment", _spy)

    summary = await syncer.full_sync()

    assert summary["processed"] == 1
    assert seen_ingest_calls[0][0] == "ST_ATT"
    assert seen_ingest_calls[0][1] is False
    assert isinstance(seen_ingest_calls[0][2], set)
    assert [call[0] for call in eval_calls] == ["ST_ATT"]
    assert len(eval_calls) == 1

    # Direct calls preserve immediate evaluation with bundle-file and ground-truth
    # synchronization enabled by default; exercise them through the real evaluator.
    eval_calls.clear()
    _config_graph(
        monkeypatch,
        enabled=True,
        include_human_curated=True,
        include_shared_tags=True,
        sync_bundle_files=True,
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", real_evaluate
    )
    store.search_calls.clear()
    manual_calls: list[tuple] = []
    tag_calls: list[tuple] = []
    regen_calls: list[tuple[object, int]] = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_manual_relations",
        lambda *args, **kwargs: manual_calls.append((args, kwargs)) or 0,
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_shared_tags",
        lambda *args, **kwargs: tag_calls.append((args, kwargs)) or 0,
    )

    def _record_regen(*args, **kwargs):
        item_key = kwargs.get("item_key", args[0] if args else None)
        regen_calls.append((item_key, len(store.search_calls)))

    monkeypatch.setattr(
        "zocrates.rag.bundle_catalog.regenerate_item_relations_md", _record_regen
    )

    att = syncer.db.get_standalone_attachments()[0]
    result = await syncer._ingest_standalone_attachment(att, force=True)
    assert result == "processed"
    assert len(store.search_calls) == 1
    assert len(manual_calls) == 1
    assert len(tag_calls) == 1
    # Conversion writes its own relations file before graph evaluation; the
    # evaluator's bundle-file regeneration runs after its store search.
    assert any(
        item_key == "ST_ATT" and search_count >= 1
        for item_key, search_count in regen_calls
    )


# ---------------------------------------------------------------------------
# Cleared and initially empty notes are not evaluated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_cleared_and_initial_empty_notes_not_evaluated(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(sqlite_path, 10, "CLEAR_N", "Clear Note", "<p>Initially non-empty phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _add_note(sqlite_path, 10, "CLEAR_N", "Clear Note", "<p></p>")
    _add_note(sqlite_path, 11, "EMPTY_N", "Empty Note", "<p></p>")

    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    assert eval_calls == []
    assert store.search_calls == []


# ---------------------------------------------------------------------------
# Metadata-only item
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_evaluates_new_metadata_item_once(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "META1",
        "Metadata Paper",
        "A substantive abstract describing metadata-only research.",
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["processed"] == 1
    assert [call[0] for call in eval_calls] == ["META1"]
    assert [call[0] for call in store.ingest_doc_calls] == ["META1"]


# ---------------------------------------------------------------------------
# Post-loop batch symmetry with instrumented store/corpus state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_post_loop_batch_symmetry_and_order(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "DOC1",
        "Quantum Entanglement in Crystals",
        "Quantum entanglement enables correlated crystal states.",
    )
    _add_metadata_item(
        sqlite_path,
        2,
        "DOC2",
        "Protein Folding Dynamics",
        "Protein folding pathways guide molecular dynamics.",
    )

    def _asymmetric_search(query, corpus):
        if "quantum" in query.lower():
            return [
                SearchResult(
                    chunk_text="protein folding corroborating passage",
                    item_key="DOC2",
                    item_id=2,
                    heading_path=[],
                    chunk_index=1,
                    score=0.04,
                    raw_semantic_score=0.70,
                    retrieval_method="hybrid",
                    chunk_type="text",
                )
            ]
        return []

    store.search_handler = _asymmetric_search
    store.events.clear()
    _config_graph(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["processed"] == 2
    # Both documents ingested before either search ran.
    assert store.events[:2] == [
        ("ingest_document", "DOC1"),
        ("ingest_document", "DOC2"),
    ]
    search_events = [event for event in store.events if event[0] == "search"]
    assert len(search_events) == 2
    queries = " || ".join(call["query"].lower() for call in store.search_calls)
    assert "quantum" in queries
    assert "protein" in queries
    for call in store.search_calls:
        assert call["corpus_keys"] == {"DOC1", "DOC2"}
    first_search_idx = next(i for i, e in enumerate(store.events) if e[0] == "search")
    last_ingest_idx = max(
        i for i, e in enumerate(store.events) if e[0] == "ingest_document"
    )
    assert first_search_idx > last_ingest_idx

    with _open_meta_db(cache_dir) as conn:
        edges = conn.execute(
            "SELECT relation_type FROM item_relations "
            "WHERE source_key = 'DOC1' AND target_key = 'DOC2'"
        ).fetchall()
    assert len(edges) == 1
    assert edges[0]["relation_type"] == "hybrid_search"


@pytest.mark.asyncio
async def test_full_sync_real_vector_store_post_loop_asymmetric_discovery(
    tmp_path: Path, monkeypatch
):
    """Real VectorStore corpus visibility and asymmetric retrieval after all ingestions."""
    syncer, _, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    embedder = _KeywordAsymmetricEmbedder()
    store = VectorStore(
        chroma_dir=zotero_dir / "zocrates-data" / "chroma",
        fts_db_path=zotero_dir / "zocrates-data" / "fts_index.db",
        embedder=embedder,
    )
    syncer.store = store

    _add_parent(sqlite_path, 1, "PAPER_D1", "Doc One")
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 11, "DOC1", parent_item_id=1, filename="doc1.pdf"
    )
    _add_parent(sqlite_path, 2, "PAPER_D2", "Doc Two")
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 22, "DOC2", parent_item_id=2, filename="doc2.pdf"
    )
    _preseed_conversion_keywords(cache_dir, "DOC1", ["quantum"])
    _preseed_conversion_keywords(cache_dir, "DOC2", ["protein"])
    _install_fake_converter(
        syncer,
        markdown_map={
            "DOC1": "# Doc One\n\nPlain body about crystals and lattice structures.",
            "DOC2": "# Quantum Lattices\n\nQuantum effects emerge in optical lattice simulations.",
        },
    )
    _config_graph(monkeypatch)

    snapshots: list[dict] = []
    original_search = store.search

    def _instrumented_search(query, *args, **kwargs):
        visible: dict[str, dict[str, str]] = {}
        for key in ("DOC1", "DOC2"):
            chunk_ids = store.get_all_chunk_ids_for_item(key)
            fetched = store._fetch_chunks(chunk_ids)
            visible[key] = {
                chunk_id: fetched[chunk_id]["text"]
                for chunk_id in chunk_ids
                if chunk_id in fetched
            }
        results = original_search(query, *args, **kwargs)
        snapshots.append(
            {
                "query": query,
                "visible": visible,
                "result_keys": [result.item_key for result in results],
            }
        )
        return results

    monkeypatch.setattr(store, "search", _instrumented_search)

    try:
        summary = await syncer.full_sync()

        assert summary["errors"] == 0
        assert summary["processed"] == 2
        assert len(snapshots) == 2

        for snapshot in snapshots:
            for key in ("DOC1", "DOC2"):
                assert snapshot["visible"][key], f"{key} chunks must be visible at query time"
            assert any(
                "crystal" in text.lower()
                for text in snapshot["visible"]["DOC1"].values()
            )
            assert any(
                "quantum" in text.lower()
                for text in snapshot["visible"]["DOC2"].values()
            )

        # Sorted evaluation: DOC1 query runs first and asymmetrically finds DOC2;
        # DOC2's query (protein axis) does not retrieve DOC1's crystal chunk.
        assert "quantum" in snapshots[0]["query"].lower()
        assert "protein" in snapshots[1]["query"].lower()
        assert "DOC2" in snapshots[0]["result_keys"]
        assert "DOC1" not in snapshots[1]["result_keys"]

        assert any(
            "doc one" in text.lower() and "quantum" in text.lower()
            for text in embedder.texts
        )
        assert any(
            "doc two" in text.lower() and "protein" in text.lower()
            for text in embedder.texts
        )

        with _open_meta_db(cache_dir) as conn:
            edges = conn.execute(
                "SELECT relation_type FROM item_relations "
                "WHERE source_key = 'DOC1' AND target_key = 'DOC2'"
            ).fetchall()
        assert len(edges) == 1
        assert edges[0]["relation_type"] == "hybrid_search"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Failure atomicity, isolation, and no retry after failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_skips_unprocessed_key_and_isolates_tail_failures(
    tmp_path: Path, monkeypatch, caplog
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(sqlite_path, 1, "GOOD1", "Good One", "Substantive abstract one.")
    _add_metadata_item(sqlite_path, 2, "BAD_ITEM", "Bad Item", "Substantive abstract two.")
    _add_metadata_item(sqlite_path, 3, "GOOD2", "Good Two", "Substantive abstract three.")

    from zocrates.rag import document_processor as dp

    original_materialize = dp.materialize_item_metadata_bundle

    def _materialize(item, syncer_arg, *args, **kwargs):
        if item.item_key == "BAD_ITEM":
            raise RuntimeError("simulated conversion failure")
        return original_materialize(item, syncer_arg, *args, **kwargs)

    monkeypatch.setattr(dp, "materialize_item_metadata_bundle", _materialize)
    _config_graph(monkeypatch)

    eval_calls = _record_evaluations(
        monkeypatch,
        side_effect=lambda key, *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("simulated evaluation failure")
        )
        if key == "GOOD1"
        else None,
    )

    with caplog.at_level(logging.WARNING):
        summary = await syncer.full_sync()

    assert summary["errors"] == 1
    assert summary["processed"] == 2
    assert summary["auto_aborted"] is False
    assert [call[0] for call in eval_calls] == ["GOOD1", "GOOD2"]
    assert store.ingest_doc_calls and {c[0] for c in store.ingest_doc_calls} == {
        "GOOD1",
        "GOOD2",
    }
    assert any("GOOD1" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_full_sync_eval_failure_no_retry_and_recompute_recovers(
    tmp_path: Path, monkeypatch, caplog
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    # DOC2 is already current before the first run.
    _seed_cached_document(
        cache_dir,
        store,
        "DOC2",
        content_type="application/pdf",
        title="Protein Folding Dynamics",
        parent_item_key="PAPER2",
    )
    _add_parent(sqlite_path, 2, "PAPER2", "Protein Folding Dynamics")
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        22,
        "DOC2",
        parent_item_id=2,
    )
    _add_metadata_item(
        sqlite_path,
        1,
        "DOC1",
        "Quantum Entanglement in Crystals",
        "Quantum entanglement enables correlated crystal states.",
    )
    store.search_handler = _search_all_other_keys()
    _config_graph(monkeypatch)

    calls = []

    def _failing_evaluate(item_key, syncer_arg, *args, **kwargs):
        calls.append(item_key)
        raise RuntimeError("simulated evaluation outage")

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _failing_evaluate
    )

    with caplog.at_level(logging.WARNING):
        summary = await syncer.full_sync()
    assert summary["errors"] == 0
    assert summary["processed"] == 1
    assert calls == ["DOC1"]
    assert any("DOC1" in record.getMessage() for record in caplog.records)

    # A subsequent no-op sync must not retry the failed key.
    retry_calls: list[str] = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges",
        lambda key, *_a, **_k: retry_calls.append(key) or [],
    )
    summary2 = await syncer.full_sync()
    assert summary2["processed"] == 0
    assert retry_calls == []

    # /graph/recompute recovers the missing edge using the real graph engine.
    client = TestClient(
        app, headers={"Authorization": f"Bearer {get_auth_token()}"}
    )
    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer):
        res = client.post("/graph/recompute", json={"item_keys": ["DOC1"]})
    assert res.status_code == 200
    assert res.json()["recomputed_count"] == 1
    with _open_meta_db(cache_dir) as conn:
        edges = conn.execute(
            "SELECT relation_type FROM item_relations "
            "WHERE source_key = 'DOC1' AND target_key = 'DOC2'"
        ).fetchall()
    assert len(edges) == 1
    assert edges[0]["relation_type"] == "hybrid_search"


@pytest.mark.asyncio
async def test_full_sync_note_eval_failure_no_retry_and_recompute_or_reingest_recovers(
    tmp_path: Path, monkeypatch, caplog
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(
        sqlite_path,
        10,
        "NOTE_PEER",
        "Protein Folding Note",
        "<p>Peptide and protein folding notes.</p>",
    )
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _add_note(
        sqlite_path,
        11,
        "NOTE_FAIL",
        "Quantum Lattice Note",
        "<p>Quantum lattice memory note.</p>",
    )
    store.search_handler = _search_all_other_keys()
    _config_graph(monkeypatch)

    from zocrates.rag.graph_engine import evaluate_and_persist_edges as real_evaluate

    failing_calls: list[str] = []

    def _failing_evaluate(item_key, syncer_arg, *args, **kwargs):
        failing_calls.append(item_key)
        raise RuntimeError("simulated note evaluation outage")

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _failing_evaluate
    )

    with caplog.at_level(logging.WARNING):
        summary = await syncer.full_sync()
    assert summary["errors"] == 0
    assert failing_calls == ["NOTE_FAIL"]
    assert any("NOTE_FAIL" in record.getMessage() for record in caplog.records)

    # A later no-op full sync must not retry the failed note.
    retry_calls: list[str] = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges",
        lambda key, *_args, **_kwargs: retry_calls.append(key) or [],
    )
    summary_noop = await syncer.full_sync()
    assert summary_noop["processed"] == 0
    assert retry_calls == []

    # /graph/recompute recovers with the real graph engine.
    client = TestClient(app, headers={"Authorization": f"Bearer {get_auth_token()}"})
    with patch("zocrates.fast_api_app.get_syncer", return_value=syncer):
        res = client.post("/graph/recompute", json={"item_keys": ["NOTE_FAIL"]})
    assert res.status_code == 200
    assert res.json()["recomputed_count"] == 1
    with _open_meta_db(cache_dir) as conn:
        edges = conn.execute(
            "SELECT relation_type FROM item_relations "
            "WHERE source_key = 'NOTE_FAIL' AND target_key = 'NOTE_PEER'"
        ).fetchall()
    assert len(edges) == 1
    assert edges[0]["relation_type"] == "hybrid_search"

    # Manual note re-ingest also recovers immediately after edge removal.
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", real_evaluate
    )
    with _open_meta_db(cache_dir) as conn:
        conn.execute("DELETE FROM item_relations")
    result = await syncer.sync_item("NOTE_FAIL", force=True)
    assert result == "processed"
    with _open_meta_db(cache_dir) as conn:
        edges = conn.execute(
            "SELECT relation_type FROM item_relations "
            "WHERE source_key = 'NOTE_FAIL' AND target_key = 'NOTE_PEER'"
        ).fetchall()
    assert len(edges) == 1
    assert edges[0]["relation_type"] == "hybrid_search"


# ---------------------------------------------------------------------------
# Graph disabled -> enabled no retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_graph_disabled_then_enabled_no_retry(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "DOC1",
        "Disabled Graph Paper",
        "Substantive abstract while graph is disabled.",
    )
    _config_graph(monkeypatch, enabled=False, sync_bundle_files=True)
    eval_calls = _record_evaluations(monkeypatch)
    manual_calls = []
    tag_calls = []
    regen_calls = []
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_manual_relations",
        lambda *args, **kwargs: manual_calls.append(1) or 0,
    )
    monkeypatch.setattr(
        "zocrates.rag.graph_engine.sync_shared_tags",
        lambda *args, **kwargs: tag_calls.append(1) or 0,
    )
    def _record_regen(item_key, cache_dir_arg=None, target_bundle_dir=None, **kwargs):
        # Metadata bundle materialization writes its own bundle-local relations file;
        # the full_sync tail uses no target_bundle_dir.
        if target_bundle_dir is None:
            regen_calls.append(item_key)

    monkeypatch.setattr(
        "zocrates.rag.bundle_catalog.regenerate_item_relations_md", _record_regen
    )

    summary = await syncer.full_sync()
    assert summary["processed"] == 1
    assert eval_calls == []
    assert manual_calls == []
    assert tag_calls == []
    assert regen_calls == []

    _config_graph(
        monkeypatch,
        enabled=True,
        include_human_curated=True,
        include_shared_tags=True,
        sync_bundle_files=True,
    )
    summary2 = await syncer.full_sync()
    assert summary2["processed"] == 0
    assert eval_calls == []
    assert len(manual_calls) == 1
    assert len(tag_calls) == 1
    assert regen_calls == ["DOC1"]


# ---------------------------------------------------------------------------
# Cancellation skips tail evaluation, including standalone attachments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_cancelled_before_tail_skips_evaluation(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "META_CANCEL",
        "Metadata Cancel",
        "Substantive abstract before cancellation.",
    )
    _add_attachment_with_file(
        zotero_dir,
        sqlite_path,
        10,
        "ST_ATT_CANCEL",
        parent_item_id=None,
    )
    _install_fake_converter(syncer)
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    polls = {"count": 0}

    def cancel_check() -> bool:
        polls["count"] += 1
        # Poll 1: post-staleness; poll 2: after item; poll 3: after attachment.
        return polls["count"] >= 3

    summary = await syncer.full_sync(cancel_check=cancel_check)

    assert summary["cancelled"] is True
    assert {c[0] for c in store.ingest_doc_calls} == {"META_CANCEL", "ST_ATT_CANCEL"}
    assert eval_calls == []


@pytest.mark.asyncio
async def test_full_sync_auto_abort_skips_tail_evaluation(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path, 1, "GOOD_META", "Good Metadata", "Substantive abstract one."
    )
    _add_metadata_item(
        sqlite_path, 2, "FAIL_META", "Fail Metadata", "Substantive abstract two."
    )
    from zocrates.rag import document_processor as dp

    original_materialize = dp.materialize_item_metadata_bundle

    def _materialize(item, syncer_arg, *args, **kwargs):
        if item.item_key == "FAIL_META":
            raise RuntimeError("simulated conversion failure")
        return original_materialize(item, syncer_arg, *args, **kwargs)

    monkeypatch.setattr(dp, "materialize_item_metadata_bundle", _materialize)
    monkeypatch.setattr(
        "zocrates.rag.library_syncer.get_sync_auto_abort_failures",
        lambda *args, **kwargs: 1,
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["auto_aborted"] is True
    assert summary["processed"] == 1
    assert summary["errors"] == 1
    assert [c[0] for c in store.ingest_doc_calls] == ["GOOD_META"]
    assert eval_calls == []
    assert store.search_calls == []


# ---------------------------------------------------------------------------
# Additive persistence retention via real graph engine
# ---------------------------------------------------------------------------


def test_evaluate_and_persist_edges_is_additive_max_retention(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _seed_cached_document(
        cache_dir,
        store,
        "DOC1",
        content_type="application/pdf",
        title="Quantum Entanglement in Crystals",
        abstract="Quantum entanglement enables correlated crystal states.",
    )
    _seed_cached_document(
        cache_dir,
        store,
        "DOC2",
        content_type="application/pdf",
        title="Protein Folding Dynamics",
        abstract="Protein folding pathways guide molecular dynamics.",
    )
    with _open_meta_db(cache_dir) as conn:
        conn.execute(
            """
            INSERT INTO item_relations
                (source_key, target_key, score, relation_type, match_evidence, updated_at)
            VALUES
                ('DOC1', 'DOC2', 0.95, 'hybrid_search', '{}', '2026-01-01'),
                ('DOC2', 'DOC1', 0.95, 'hybrid_search', '{}', '2026-01-01'),
                ('DOC1', 'STALE', 0.80, 'hybrid_search', '{}', '2026-01-01')
            """
        )

    store.search_handler = lambda query, corpus: [
        SearchResult(
            chunk_text="lower score candidate passage",
            item_key="DOC2",
            item_id=2,
            heading_path=[],
            chunk_index=1,
            score=0.02,
            raw_semantic_score=0.70,
            retrieval_method="hybrid",
            chunk_type="text",
        )
    ]
    _config_graph(monkeypatch)

    from zocrates.rag.graph_engine import evaluate_and_persist_edges

    evaluate_and_persist_edges(
        "DOC1", syncer, sync_bundle_files=False, sync_ground_truth=False
    )

    with _open_meta_db(cache_dir) as conn:
        rows = conn.execute(
            "SELECT source_key, target_key, score FROM item_relations "
            "WHERE source_key = 'DOC1'"
        ).fetchall()
    scores = {(r["source_key"], r["target_key"]): r["score"] for r in rows}
    assert scores[("DOC1", "DOC2")] == 0.95
    assert scores[("DOC1", "STALE")] == 0.80


# ---------------------------------------------------------------------------
# Multi-attachment + child-note batch and live-note expansion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_multi_attachment_and_child_note_batch(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    # Seed an up-to-date standalone note that should only be included via
    # live-note expansion.
    _add_note(sqlite_path, 10, "STAND_NOTE", "Standing Note", "<p>Standing note phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1
    store.events.clear()

    _add_parent(sqlite_path, 1, "PAPER1", "Paper One")
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 2, "ATT1", parent_item_id=1, filename="a.pdf"
    )
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 3, "ATT2", parent_item_id=1, filename="b.pdf"
    )
    _add_note(
        sqlite_path,
        11,
        "CHILD_NOTE",
        "Child Note",
        "<p>Child note phrase.</p>",
        parent_item_id=1,
    )
    _install_fake_converter(syncer)
    _config_graph(monkeypatch)

    def _record_eval(item_key, *_args, **_kwargs):
        store.events.append(("eval", item_key))

    eval_calls = _record_evaluations(monkeypatch, side_effect=_record_eval)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    evaluated_keys = [call[0] for call in eval_calls]
    assert evaluated_keys == sorted(
        ["ATT1", "ATT2", "CHILD_NOTE", "STAND_NOTE"], key=lambda k: k
    )
    assert {c[0] for c in store.ingest_doc_calls} == {"ATT1", "ATT2"}

    eval_indices = [i for i, event in enumerate(store.events) if event[0] == "eval"]
    ingest_indices = [
        i
        for i, event in enumerate(store.events)
        if event[0] in {"ingest_document", "ingest_note_document"}
    ]
    assert eval_indices and ingest_indices
    assert min(eval_indices) > max(ingest_indices)


@pytest.mark.asyncio
async def test_full_sync_multi_attachment_partial_failure_records_successful_key(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "PAPER1", "Paper One")
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 2, "ATT_OK", parent_item_id=1, filename="a.pdf"
    )
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 3, "ATT_FAIL", parent_item_id=1, filename="b.pdf"
    )
    _install_fake_converter(syncer)
    original_convert = syncer.processor.get_or_convert

    def _fail_second_attachment(item_key, *args, **kwargs):
        if item_key == "ATT_FAIL":
            raise RuntimeError("simulated second attachment failure")
        return original_convert(item_key, *args, **kwargs)

    monkeypatch.setattr(syncer.processor, "get_or_convert", _fail_second_attachment)
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["errors"] == 1
    assert summary["auto_aborted"] is False
    assert [c[0] for c in store.ingest_doc_calls] == ["ATT_OK"]
    assert [call[0] for call in eval_calls] == ["ATT_OK"]


# ---------------------------------------------------------------------------
# Zero-chunk / empty-markdown attachment not recorded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_zero_chunk_and_empty_markdown_attachments_not_recorded(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 10, "EMPTY_MD", parent_item_id=None, filename="empty.pdf"
    )
    _add_attachment_with_file(
        zotero_dir, sqlite_path, 11, "ZERO_CHUNK", parent_item_id=None, filename="zero.pdf"
    )
    _install_fake_converter(syncer, markdown_map={"EMPTY_MD": "   "})
    monkeypatch.setattr(
        "zocrates.rag.library_syncer.chunk_markdown", lambda *args, **kwargs: []
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["processed"] == 0
    assert summary["skipped"] == 2
    assert store.ingest_doc_calls == []
    assert eval_calls == []


# ---------------------------------------------------------------------------
# Edited metadata-only item reingestion is recorded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_sync_edited_metadata_item_recorded(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "META_EDIT",
        "Original Metadata Title",
        "Original substantive abstract.",
    )
    _config_graph(monkeypatch, enabled=False)
    await syncer.full_sync()
    assert [c[0] for c in store.ingest_doc_calls] == ["META_EDIT"]
    store.ingest_doc_calls.clear()

    _add_metadata_item(
        sqlite_path,
        1,
        "META_EDIT",
        "Edited Metadata Title",
        "Edited substantive abstract with new content.",
    )
    _config_graph(monkeypatch, enabled=True)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["processed"] == 1
    assert [c[0] for c in store.ingest_doc_calls] == ["META_EDIT"]
    assert [call[0] for call in eval_calls] == ["META_EDIT"]


# ---------------------------------------------------------------------------
# Bounded helper dedupe, per-key lock, and exception isolation
# ---------------------------------------------------------------------------


def test_evaluate_graph_changed_keys_dedupe_lock_and_isolation(monkeypatch):
    syncer = LibrarySyncer.__new__(LibrarySyncer)
    syncer._zotero_data_dir = Path("/tmp/zocrates-helper-test")

    held: set[str] = set()
    entered_order: list[str] = []

    class TrackingLock:
        def __init__(self, key: str):
            self.key = key

        def __enter__(self):
            held.add(self.key)
            entered_order.append(self.key)
            return self

        def __exit__(self, exc_type, exc, tb):
            held.discard(self.key)
            return False

    monkeypatch.setattr(syncer, "_note_lock", lambda key: TrackingLock(key))

    calls: list[tuple[str, bool, bool]] = []

    def _fake_eval(
        item_key,
        syncer_arg,
        *,
        sync_bundle_files=False,
        sync_ground_truth=False,
    ):
        assert item_key in held, "evaluation must run while holding per-key lock"
        calls.append((item_key, sync_bundle_files, sync_ground_truth))
        if item_key == "B":
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(
        "zocrates.rag.graph_engine.evaluate_and_persist_edges", _fake_eval
    )

    syncer.evaluate_graph_changed_keys([])
    syncer.evaluate_graph_changed_keys(set())
    syncer.evaluate_graph_changed_keys(None)
    assert calls == []

    syncer.evaluate_graph_changed_keys(
        ["B", "A", "A", "C"], sync_bundle_files=True, sync_ground_truth=True
    )

    assert [c[0] for c in calls] == ["A", "B", "C"]
    assert all(call[1:] == (True, True) for call in calls)
    assert entered_order == ["A", "B", "C"]
    assert held == set()


# ---------------------------------------------------------------------------
# Startup-refreshed note, later no-op, and new-paper expansion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_refreshed_note_then_noop_and_handler_expansion(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(sqlite_path, 10, "NOTE_START", "Startup Note", "<p>Startup note phrase.</p>")
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    # Startup sweep processes the note without any graph evaluation.
    sweep = syncer.sync_metadata_staleness()
    assert sweep["notes_indexed"] == 1
    assert eval_calls == []
    assert store.search_calls == []

    # No-op full_sync does not expand all notes and evaluates nothing.
    summary_noop = await syncer.full_sync()
    assert summary_noop["processed"] == 0
    assert eval_calls == []

    # Later non-note full_sync triggers live-note expansion.
    _add_metadata_item(
        sqlite_path,
        1,
        "PAPER_NEW",
        "New Paper",
        "New substantive abstract about graph connections.",
    )
    summary_new = await syncer.full_sync()
    assert summary_new["processed"] == 1
    assert sorted(call[0] for call in eval_calls) == ["NOTE_START", "PAPER_NEW"]


@pytest.mark.asyncio
async def test_live_note_expansion_only_for_non_note_full_sync_and_not_direct(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(sqlite_path, 10, "NOTE1", "Existing Note", "<p>Existing note phrase.</p>")
    assert syncer.refresh_note_bundles()["indexed"] == 1

    # Adding a new paper expands all live notes.
    _add_metadata_item(
        sqlite_path, 1, "NEW_PAPER", "New Paper", "New paper substantive abstract."
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)
    await syncer.full_sync()
    assert [c[0] for c in eval_calls] == ["NEW_PAPER", "NOTE1"]

    # No-op sync does no expansion.
    eval_calls.clear()
    await syncer.full_sync()
    assert eval_calls == []

    # Note-only full sync evaluates only the processed note.
    _add_note(sqlite_path, 11, "NOTE2", "Second Note", "<p>Second note phrase.</p>")
    await syncer.full_sync()
    assert [c[0] for c in eval_calls] == ["NOTE2"]

    # Direct paper ingestion does not trigger all-notes expansion.
    eval_calls.clear()
    _add_metadata_item(
        sqlite_path, 2, "DIRECT_PAPER", "Direct Paper", "Direct paper substantive abstract."
    )
    result = await syncer._ingest_item(2, "DIRECT_PAPER", "Direct Paper")
    assert result == "processed"
    assert [c[0] for c in eval_calls] == ["DIRECT_PAPER"]


@pytest.mark.asyncio
async def test_live_note_expansion_filters_trashed_parent_and_orphan_notes(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "P_ACTIVE", "Active Parent")
    _add_parent(sqlite_path, 2, "P_TRASH", "Trashed Parent")
    _add_note(
        sqlite_path, 10, "ST_ACTIVE", "Active Standalone", "<p>Active standalone body.</p>"
    )
    _add_note(
        sqlite_path,
        11,
        "CH_ACTIVE",
        "Active Child",
        "<p>Active child body.</p>",
        parent_item_id=1,
    )
    _add_note(
        sqlite_path,
        12,
        "CH_TRASH",
        "Trashed Parent Child",
        "<p>Trashed child body.</p>",
        parent_item_id=2,
    )
    _add_note(
        sqlite_path,
        13,
        "CH_ORPHAN",
        "Orphan Child",
        "<p>Orphan child body.</p>",
        parent_item_id=999,
    )
    assert syncer.refresh_note_bundles()["indexed"] == 4

    _mark_deleted(sqlite_path, 2)
    _add_metadata_item(
        sqlite_path, 3, "NEW_PAPER", "New Paper", "New paper substantive abstract."
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    evaluated_keys = {call[0] for call in eval_calls}
    # ST_ACTIVE and CH_ACTIVE were already indexed before this sync and are
    # included only through live-note expansion; trashed-parent and orphan
    # notes must be excluded.
    assert {"ST_ACTIVE", "CH_ACTIVE"} <= evaluated_keys
    assert "CH_TRASH" not in evaluated_keys
    assert "CH_ORPHAN" not in evaluated_keys


@pytest.mark.asyncio
async def test_live_note_expansion_skips_when_parent_lookup_fails(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_parent(sqlite_path, 1, "P_ACTIVE", "Active Parent")
    _add_note(
        sqlite_path, 10, "ST_NOTE", "Active Standalone", "<p>Standalone note body.</p>"
    )
    _add_note(
        sqlite_path,
        11,
        "CH_NOTE",
        "Active Child",
        "<p>Child note body.</p>",
        parent_item_id=1,
    )
    assert syncer.refresh_note_bundles()["indexed"] == 2
    _add_metadata_item(
        sqlite_path, 2, "NEW_PAPER", "New Paper", "New paper substantive abstract."
    )
    _config_graph(monkeypatch)
    eval_calls = _record_evaluations(monkeypatch)

    original_get_active = syncer.db.get_active_item_keys

    def _fail_expansion_parent_lookup(keys):
        if list(keys) == ["P_ACTIVE"]:
            raise RuntimeError("parent activity lookup failed")
        return original_get_active(keys)

    monkeypatch.setattr(
        syncer.db, "get_active_item_keys", _fail_expansion_parent_lookup
    )

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    evaluated_keys = {call[0] for call in eval_calls}
    assert "P_ACTIVE" in evaluated_keys
    assert "ST_NOTE" not in evaluated_keys
    assert "CH_NOTE" not in evaluated_keys


@pytest.mark.asyncio
async def test_live_note_expansion_no_meta_note_causes_zero_store_search(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(
        sqlite_path,
        10,
        "NO_META_NOTE",
        "No Meta Note",
        "<p>Note body without conversion metadata row.</p>",
    )
    assert syncer.refresh_note_bundles()["indexed"] == 1
    _add_metadata_item(
        sqlite_path, 1, "NEW_PAPER", "New Paper", "New paper substantive abstract."
    )
    _config_graph(monkeypatch)

    from zocrates.rag import graph_engine as ge

    real_evaluate = ge.evaluate_and_persist_edges
    eval_keys: list[str] = []

    def _tracked_evaluate(item_key, syncer_arg, *args, **kwargs):
        eval_keys.append(item_key)
        return real_evaluate(item_key, syncer_arg, *args, **kwargs)

    monkeypatch.setattr(ge, "evaluate_and_persist_edges", _tracked_evaluate)

    original_staleness = syncer.sync_metadata_staleness

    def _staleness_without_note_meta(*args, **kwargs):
        res = original_staleness(*args, **kwargs)
        with _open_meta_db(cache_dir) as conn:
            conn.execute(
                "DELETE FROM conversion_meta WHERE item_key = ?", ("NO_META_NOTE",)
            )
        return res

    monkeypatch.setattr(syncer, "sync_metadata_staleness", _staleness_without_note_meta)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    assert sorted(eval_keys) == ["NEW_PAPER", "NO_META_NOTE"]
    assert len(store.search_calls) == 1
    assert "new paper" in store.search_calls[0]["query"].lower()


@pytest.mark.asyncio
async def test_live_note_expansion_excludes_empty_live_notes(
    tmp_path: Path, monkeypatch
):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_note(
        sqlite_path,
        10,
        "NOTE_NONEMPTY",
        "Nonempty Live Note",
        "<p>Substantive live note content.</p>",
    )
    _add_note(
        sqlite_path,
        11,
        "NOTE_CLEARED",
        "Cleared Live Note",
        "<p>Content that will be cleared.</p>",
    )
    assert syncer.refresh_note_bundles()["indexed"] == 2
    _add_note(sqlite_path, 11, "NOTE_CLEARED", "Cleared Live Note", "<p></p>")
    _add_note(sqlite_path, 12, "NOTE_EMPTY", "Blank Live Note", "<p></p>")
    assert syncer.refresh_note_bundles()["cleared"] == 1

    _add_metadata_item(
        sqlite_path,
        1,
        "NEW_PAPER",
        "Quantum New Paper",
        "Quantum entanglement enables correlated crystal states.",
    )
    store.search_handler = _search_all_other_keys()
    _config_graph(monkeypatch)

    from zocrates.rag import graph_engine as ge

    real_evaluate = ge.evaluate_and_persist_edges
    eval_keys: list[str] = []

    def _tracked_evaluate(item_key, syncer_arg, *args, **kwargs):
        eval_keys.append(item_key)
        return real_evaluate(item_key, syncer_arg, *args, **kwargs)

    monkeypatch.setattr(ge, "evaluate_and_persist_edges", _tracked_evaluate)

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    assert sorted(eval_keys) == ["NEW_PAPER", "NOTE_NONEMPTY"]
    queries = [call["query"].lower() for call in store.search_calls]
    assert len(queries) == 2
    assert any("quantum new paper" in query for query in queries)
    assert any("nonempty live note" in query for query in queries)
    assert not any("cleared live note" in query for query in queries)
    assert not any("blank live note" in query for query in queries)
    with _open_meta_db(cache_dir) as conn:
        rows = conn.execute(
            "SELECT source_key, target_key FROM item_relations"
        ).fetchall()
    edges = {(row["source_key"], row["target_key"]) for row in rows}
    assert any(
        {source, target} == {"NEW_PAPER", "NOTE_NONEMPTY"}
        for source, target in edges
    )
    endpoints = {source for source, _ in edges} | {target for _, target in edges}
    assert "NOTE_CLEARED" not in endpoints
    assert "NOTE_EMPTY" not in endpoints


# ---------------------------------------------------------------------------
# Fresh-library onboarding child-note edges (real evaluation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_library_onboarding_child_note_edges(tmp_path: Path, monkeypatch):
    syncer, store, cache_dir, sqlite_path, zotero_dir = _build_syncer(tmp_path)
    _add_metadata_item(
        sqlite_path,
        1,
        "PAPER_A",
        "Quantum Entanglement in Crystals",
        "Quantum entanglement enables correlated crystal states.",
    )
    _add_metadata_item(
        sqlite_path,
        2,
        "PAPER_B",
        "Quantum Entanglement in Optical Lattices",
        "Quantum entanglement in optical lattices probes many-body phases.",
    )
    _add_note(
        sqlite_path,
        11,
        "NOTE_CHILD",
        "Note on Entanglement",
        "<p>Child note about quantum entanglement in optical lattices.</p>",
        parent_item_id=1,
    )
    _config_graph(monkeypatch)
    store.search_handler = _search_all_other_keys()

    # Startup sweep indexes notes against a note-only corpus without graph eval.
    sweep = syncer.sync_metadata_staleness()
    assert sweep["notes_indexed"] == 1
    assert store.search_calls == []
    store.events.clear()

    summary = await syncer.full_sync()

    assert summary["errors"] == 0
    assert summary["processed"] == 2
    assert {c[0] for c in store.ingest_doc_calls} == {"PAPER_A", "PAPER_B"}
    assert len(store.search_calls) == 3

    search_indices = [i for i, e in enumerate(store.events) if e[0] == "search"]
    ingest_indices = [
        i for i, e in enumerate(store.events) if e[0] == "ingest_document"
    ]
    assert min(search_indices) > max(ingest_indices)

    with _open_meta_db(cache_dir) as conn:
        edge = conn.execute(
            "SELECT relation_type FROM item_relations "
            "WHERE source_key = 'NOTE_CHILD' AND target_key = 'PAPER_B'"
        ).fetchone()
    assert edge is not None
    assert edge["relation_type"] == "hybrid_search"
