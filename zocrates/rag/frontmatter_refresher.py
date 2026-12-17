"""
Frontmatter refresher and metadata synchronization engine for Zocrates.

Synchronizes OKF v0.2 YAML frontmatter in cached Markdown bundles with the
latest bibliographic metadata from Zotero (titles, authors, year, publication,
DOI, URL) without triggering PDF/HTML reconversion, OCR, or embedding models.
"""

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

import yaml

from zocrates.rag.bundle_catalog import (
    _FRONTMATTER_RE,
    build_frontmatter,
    generate_item_index_md,
    generate_root_index_md,
    resolve_source_path,
)
from zocrates.config import get_corpus_dir, get_fts_db_path
from zocrates.rag.document_processor import (
    _open_meta_db,
    sanitize_image_links_in_markdown,
)
from zocrates.rag.toc_generator import generate_toc, save_toc_files
from zocrates.rag.vector_store import VectorStore, _open_fts_db
from zocrates.rag.zotero_db import ZoteroDB

logger = logging.getLogger(__name__)

# Single-flight mutex protecting concurrent refresh sweeps (e.g. startup vs sync).
# Reentrant because ``sync_stale_metadata`` holds it across its dispatch to
# ``refresh_bundle_frontmatter``.
_REFRESH_LOCK = threading.RLock()

# ``sync_state`` key holding the persisted collection-catalog snapshot.
_SYNC_STATE_COLLECTIONS_KEY = "collections_catalog"


def _read_sync_state(conn: sqlite3.Connection, key: str) -> str | None:
    """Return a persisted ``sync_state`` value, or None when absent or unreadable."""
    try:
        row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error as exc:
        logger.debug("sync_state read failed for %s: %s", key, exc)
        return None
    return row["value"] if row is not None else None


def _parse_collection_snapshot(raw: str | None) -> dict[str, str] | None:
    """Parse a persisted collection-catalog snapshot; None when absent or corrupt."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {str(k): str(v) for k, v in data.items()}


def _write_collection_snapshot(cache_dir: Path, catalog: dict[str, str]) -> None:
    """Persist the collection-catalog snapshot into ``conversion_meta.db``."""
    payload = json.dumps(catalog, sort_keys=True)
    try:
        with _open_meta_db(cache_dir) as conn:
            conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_SYNC_STATE_COLLECTIONS_KEY, payload),
            )
            conn.commit()
    except sqlite3.Error as exc:
        logger.warning("Failed to persist collection catalog snapshot: %s", exc)


def refresh_bundle_frontmatter(
    zotero_dir: Path,
    target_keys: list[str] | None = None,
    dry_run: bool = False,
    sanitize_images: bool = False,
    store: VectorStore | None = None,
    cache_dir: Path | None = None,
    parent_map: Mapping[str, tuple[str | None, str | None]] | None = None,
) -> dict[str, int]:
    """Refresh YAML frontmatter and associated artifacts across target or all cached bundles.

    Args:
        zotero_dir: Root Zotero profile directory containing zotero.sqlite and storage/.
        target_keys: Optional list of attachment or note item keys to refresh.
            If None, scans all cached bundles in conversion_meta.db.
        dry_run: If True, previews changes without writing to disk or database.
        sanitize_images: If True, converts legacy file:/// URIs in document.md to images/.
        store: Optional existing VectorStore instance for FTS5 and Chroma updates.
        cache_dir: Optional explicit corpus directory. Defaults to
            zotero_dir / "zocrates-data" / "corpus".
        parent_map: Optional ``{attachment_key: (parent_key, parent_item_type)}`` map
            from ``ZoteroDB.get_attachment_parent_map()``. When supplied, an attachment
            whose live parent is known overrides a stored ``parent_item_key`` (repairing
            bundles converted while the attachment was still standalone). Keys absent
            from the map, and attachments whose live state is standalone, keep the
            stored parent and skip all parent-linkage writes. Defaults to None
            (legacy/direct callers: stored values only, no parent-linkage writes).

    Returns:
        Summary dict containing counts of total, updated, skipped, and errored items.
    """
    if cache_dir is None:
        cache_dir = get_corpus_dir(zotero_dir)

    sqlite_path = zotero_dir / "zotero.sqlite"
    storage_dir = zotero_dir / "storage"
    meta_db_path = cache_dir / "conversion_meta.db"

    if not sqlite_path.exists():
        logger.error("Zotero database not found at %s", sqlite_path)
        return {"total": 0, "updated": 0, "skipped": 0, "errored": 0}

    if not meta_db_path.exists():
        logger.info("No conversion_meta.db found at %s; nothing to refresh", meta_db_path)
        return {"total": 0, "updated": 0, "skipped": 0, "errored": 0}

    # Watermark stamped into ``updated_at`` after a refresh. Captured before any
    # Zotero row is read so that an item edited *during* the sweep still compares
    # newer than the watermark on the next sweep instead of being masked.
    sweep_started_at = datetime.now(timezone.utc).isoformat()

    db = ZoteroDB(sqlite_path, storage_dir)

    with _open_meta_db(cache_dir) as meta_conn:
        if target_keys:
            placeholders = ",".join("?" for _ in target_keys)
            rows = meta_conn.execute(
                f"SELECT * FROM conversion_meta WHERE item_key IN ({placeholders})",
                target_keys,
            ).fetchall()
        else:
            rows = meta_conn.execute(
                "SELECT * FROM conversion_meta ORDER BY item_key"
            ).fetchall()

    if not rows:
        return {"total": 0, "updated": 0, "skipped": 0, "errored": 0}

    fts_path = store.fts_path if store is not None else get_fts_db_path(zotero_dir)
    fts_available = fts_path.exists()

    total = len(rows)
    updated = 0
    skipped = 0
    errored = 0
    noop_skipped_keys: list[str] = []

    with _REFRESH_LOCK:
        for r in rows:
            item_key = r["item_key"]
            if r["content_type"] in ("text/note", "text/zotero-metadata"):
                skipped += 1
                continue
            # Three-state parent resolution: a live parent in ``parent_map`` wins over
            # the stored value; keys absent from the map (trashed attachment or trashed
            # parent), standalone live attachments, and calls without a parent map
            # (legacy/direct callers) leave the stored parent alone and suppress
            # linkage writes (``live_parent_authoritative`` is False).
            parent_key = r["parent_item_key"] or None
            parent_type_hint = r["parent_item_type"] or None
            live_parent_authoritative = False
            if parent_map is not None and item_key in parent_map:
                live_parent, live_type = parent_map[item_key]
                if live_parent:
                    parent_key = live_parent
                    if live_type:
                        parent_type_hint = live_type
                    live_parent_authoritative = True
            bundle_dir = cache_dir / item_key
            doc_path = bundle_dir / "document.md"

            if not doc_path.exists():
                logger.warning("[%s] document.md not found on disk; skipping.", item_key)
                skipped += 1
                continue

            # Query fresh metadata from Zotero DB with single retry resilience.
            # ``parent_resolved`` records whether the *parent* lookup actually found a
            # live parent; the attachment fallback supplies bibliographic fields only
            # and must never contribute its own ``attachment`` item type.
            parent_item = None
            parent_resolved = False
            try:
                if parent_key:
                    parent_item = db.get_item_by_key(parent_key)
                    parent_resolved = parent_item is not None
                if not parent_item:
                    parent_item = db.get_item_by_key(item_key)
            except Exception as exc:
                time.sleep(0.25)
                parent_item = None
                parent_resolved = False
                try:
                    if parent_key:
                        parent_item = db.get_item_by_key(parent_key)
                        parent_resolved = parent_item is not None
                    if not parent_item:
                        parent_item = db.get_item_by_key(item_key)
                except Exception as retry_exc:
                    logger.error(
                        "Failed to read Zotero metadata for item_key=%s: %s",
                        item_key,
                        retry_exc,
                    )
                    errored += 1
                    continue

            if parent_item is None:
                logger.warning(
                    "Item %s (parent %s) no longer found in Zotero library; skipping frontmatter refresh.",
                    item_key,
                    parent_key,
                )
                skipped += 1
                continue

            col_keys = r.keys()
            title = (
                parent_item.title
                if parent_item and parent_item.title
                else (r["title"] if "title" in col_keys and r["title"] else "")
            )
            p_type = (
                parent_item.item_type
                if (parent_resolved and parent_item and parent_item.item_type)
                else parent_type_hint
            )
            colls = parent_item.collections if parent_item else []
            authors = parent_item.creators if parent_item else None
            year = parent_item.year if parent_item else None
            pub = parent_item.publication if parent_item else None
            doi = parent_item.doi if parent_item else None
            url = parent_item.url if parent_item else None
            abstract = (
                parent_item.abstract
                if parent_item and parent_item.abstract
                else (r["abstract"] if "abstract" in col_keys else None)
            )
            abstract_source = (
                "zotero"
                if (parent_item and parent_item.abstract)
                else (
                    r["abstract_source"]
                    if "abstract_source" in col_keys and r["abstract_source"]
                    else "extractive"
                )
            )

            raw_content = doc_path.read_text(encoding="utf-8")
            fm_match = _FRONTMATTER_RE.match(raw_content)
            if fm_match:
                old_fm_raw = fm_match.group(0)
                old_fm_lines = len(old_fm_raw.rstrip("\r\n").splitlines())
                body = raw_content[fm_match.end() :]
            else:
                old_fm_raw = ""
                old_fm_lines = 0
                body = raw_content

            if sanitize_images:
                body = sanitize_image_links_in_markdown(body)

            stored_path = r["source_path"] or ""
            resolved_src = resolve_source_path(stored_path, zotero_dir)
            fm_source_path = (
                stored_path
                if (
                    stored_path.startswith("storage/")
                    or stored_path.startswith("zotero://note/")
                    or stored_path.startswith("zotero://item/")
                )
                else (Path(resolved_src) if resolved_src else Path(stored_path))
            )

            keywords: list[str] | None = None
            if "keywords" in col_keys and r["keywords"]:
                try:
                    raw_kw = json.loads(r["keywords"])
                    if isinstance(raw_kw, list):
                        keywords = [str(k) for k in raw_kw if k]
                    elif isinstance(raw_kw, str):
                        keywords = [raw_kw]
                except Exception:
                    keywords = [k.strip() for k in str(r["keywords"]).split(",") if k.strip()]

            if keywords is None and fm_match:
                try:
                    parsed_yaml = yaml.safe_load(fm_match.group(1))
                    if isinstance(parsed_yaml, dict) and "keywords" in parsed_yaml:
                        yk = parsed_yaml["keywords"]
                        if isinstance(yk, list):
                            keywords = [str(k) for k in yk if k]
                        elif isinstance(yk, str):
                            keywords = [yk]
                except Exception:
                    pass

            new_fm = build_frontmatter(
                item_key=item_key,
                parent_item_type=p_type,
                title=title,
                collections=colls,
                source_path=fm_source_path,
                source_hash=r["source_hash"],
                content_type=r["content_type"],
                converter_id=r["converter_id"],
                converter_version=r["converter_version"],
                converted_at=r["converted_at"],
                parent_item_key=parent_key,
                parse_quality_score=r["parse_quality_score"]
                if "parse_quality_score" in col_keys
                else None,
                checkpoint_id=r["checkpoint_id"]
                if "checkpoint_id" in col_keys
                else None,
                authors=authors,
                year=year,
                publication=pub,
                doi=doi,
                url=url,
                keywords=keywords,
                bundle_dir=bundle_dir,
            )

            # Deterministic No-Op check
            new_fm_normalized = new_fm.replace("\r\n", "\n")
            old_fm_normalized = old_fm_raw.replace("\r\n", "\n")
            body_changed = (
                sanitize_images
                and fm_match
                and body != raw_content[fm_match.end() :]
            )

            # Self-healing check: verify if toc.json exists and matches current frontmatter line count
            toc_json_path = bundle_dir / "toc.json"
            toc_out_of_sync = False
            if not toc_json_path.exists():
                toc_out_of_sync = True
            else:
                try:
                    with open(toc_json_path, encoding="utf-8") as tf:
                        cached_toc = json.load(tf)
                    secs = cached_toc.get("sections", [])
                    if secs and secs[0].get("id") == "s0":
                        if secs[0].get("end_line") != old_fm_lines:
                            toc_out_of_sync = True
                except Exception:
                    toc_out_of_sync = True

            # Self-healing check: verify if chunk_meta has drifted Chunk 0 line boundary
            # or stale parent_item_key values (the active-scope join key) on any chunk.
            chunk_meta_out_of_sync = False
            chunk_meta_parents: set[str] = set()
            has_chunk_meta_rows = False
            if fts_available:
                try:
                    with _open_fts_db(fts_path) as conn:
                        cm_rows = conn.execute(
                            "SELECT chunk_index, chunk_type, line_end, parent_item_key "
                            "FROM chunk_meta WHERE item_key = ?",
                            (item_key,),
                        ).fetchall()
                    for cm_row in cm_rows:
                        has_chunk_meta_rows = True
                        chunk_meta_parents.add(cm_row["parent_item_key"] or "")
                        if (
                            cm_row["chunk_index"] == 0
                            and cm_row["chunk_type"] == "frontmatter"
                            and cm_row["line_end"] is not None
                            and cm_row["line_end"] != old_fm_lines
                        ):
                            chunk_meta_out_of_sync = True
                except Exception:
                    pass

            resolved_parent = parent_key or ""
            # Linkage writes are only authoritative when the attachment has a live
            # parent in the parent map; unknown parent state and legacy/direct callers
            # (parent_map=None) never write parent-linkage columns.
            parent_changed = live_parent_authoritative and (
                resolved_parent != (r["parent_item_key"] or "")
                or (p_type or "") != (r["parent_item_type"] or "")
            )
            chunk_meta_parent_out_of_sync = (
                live_parent_authoritative
                and has_chunk_meta_rows
                and any(p != resolved_parent for p in chunk_meta_parents)
            )

            if (
                new_fm_normalized == old_fm_normalized
                and not body_changed
                and not toc_out_of_sync
                and not chunk_meta_out_of_sync
                and not parent_changed
                and not chunk_meta_parent_out_of_sync
            ):
                if not dry_run:
                    noop_skipped_keys.append(item_key)
                skipped += 1
                continue

            if dry_run:
                updated += 1
                continue

            new_fm_lines = len(new_fm.rstrip("\r\n").splitlines())
            delta_l = new_fm_lines - old_fm_lines
            full_markdown = new_fm + body

            # 1. Crash-safe atomic write of document.md
            tmp_doc = bundle_dir / "document.md.tmp"
            try:
                with open(tmp_doc, "w", encoding="utf-8") as f:
                    f.write(full_markdown)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_doc, doc_path)
            except Exception as write_exc:
                logger.error("Failed atomic write for %s: %s", doc_path, write_exc)
                if tmp_doc.exists():
                    tmp_doc.unlink(missing_ok=True)
                errored += 1
                continue

            # 2. Synchronize ToC
            try:
                toc_json, toc_md = generate_toc(
                    document_md=full_markdown,
                    title=title,
                    abstract=abstract,
                    abstract_source=abstract_source,
                    item_key=item_key,
                    parent_item_key=parent_key,
                )
                save_toc_files(bundle_dir, toc_json, toc_md)
            except Exception as toc_exc:
                logger.warning("Failed to regenerate ToC for %s: %s", item_key, toc_exc)

            # 3. Synchronize chunk_meta and chunks_fts in SQLite FTS5
            is_fm_chunk = True
            fts_succeeded = True
            if fts_available:
                try:
                    with _open_fts_db(fts_path) as conn:
                        c0_row = conn.execute(
                            "SELECT chunk_type, line_end FROM chunk_meta WHERE item_key = ? AND chunk_index = 0",
                            (item_key,),
                        ).fetchone()
                        is_fm_chunk = (c0_row is None) or (c0_row["chunk_type"] == "frontmatter")

                        if c0_row and c0_row["chunk_type"] == "frontmatter" and c0_row["line_end"] is not None:
                            shift_amount = new_fm_lines - c0_row["line_end"]
                        else:
                            shift_amount = delta_l

                        if is_fm_chunk:
                            # Update Chunk 0 line boundary
                            conn.execute(
                                "UPDATE chunk_meta SET line_end = ? WHERE item_key = ? AND chunk_index = 0",
                                (new_fm_lines, item_key),
                            )
                            # Idempotently replace Chunk 0 text in chunks_fts
                            conn.execute(
                                "DELETE FROM chunks_fts WHERE chunk_id = ?",
                                (f"{item_key}::0",),
                            )
                            conn.execute(
                                "INSERT INTO chunks_fts (chunk_id, item_key, chunk_text) VALUES (?, ?, ?)",
                                (f"{item_key}::0", item_key, new_fm),
                            )

                        # Shift body chunks by shift_amount (derived from stored Chunk 0 line_end for self-healing)
                        if shift_amount != 0:
                            conn.execute(
                                "UPDATE chunk_meta SET line_start = line_start + ?, line_end = line_end + ? "
                                "WHERE item_key = ? AND chunk_index > 0",
                                (shift_amount, shift_amount, item_key),
                            )

                        # Persist the resolved parent linkage on every chunk; active-scope
                        # retrieval (search_corpus item_key="active") joins on chunk_meta.parent_item_key.
                        if parent_changed or chunk_meta_parent_out_of_sync:
                            conn.execute(
                                "UPDATE chunk_meta SET parent_item_key = ? WHERE item_key = ?",
                                (parent_key, item_key),
                            )
                        conn.commit()
                except Exception as fts_exc:
                    fts_succeeded = False
                    logger.warning(
                        "Failed to update FTS5/chunk_meta for %s: %s",
                        item_key,
                        fts_exc,
                    )

            # 4. Chroma Chunk 0 Text & Title Propagation (Zero Re-Embedding)
            # The stored document text is refreshed so any surfaced Chunk 0 shows current
            # metadata, but the embedding is preserved: Chunk 0's FTS text was replaced
            # in step 3 (so BM25 keyword search sees the new metadata) and re-embedding
            # here would cost one embedding per updated bundle on every sweep. The
            # Chunk 0 vector is only recomputed by conversion or explicit re-conversion.
            if store is not None:
                try:
                    if is_fm_chunk:
                        store.update_chunk_text_preserve_vector(f"{item_key}::0", new_fm)
                    chroma_meta = {"document_title": title}
                    if live_parent_authoritative:
                        chroma_meta["parent_item_key"] = parent_key or ""
                    store.update_metadata(item_key, chroma_meta)
                except Exception as chroma_exc:
                    logger.warning(
                        "Failed to update Chroma metadata for %s: %s",
                        item_key,
                        chroma_exc,
                    )

            # 5. Update conversion_meta.db (only record updated_at if FTS succeeded)
            new_char_count = len(full_markdown)
            now_ts = sweep_started_at
            try:
                with _open_meta_db(cache_dir) as meta_conn:
                    if fts_succeeded:
                        meta_conn.execute(
                            "UPDATE conversion_meta SET title = ?, char_count = ?, updated_at = ? WHERE item_key = ?",
                            (title, new_char_count, now_ts, item_key),
                        )
                    else:
                        meta_conn.execute(
                            "UPDATE conversion_meta SET title = ?, char_count = ? WHERE item_key = ?",
                            (title, new_char_count, item_key),
                        )
                    if abstract:
                        meta_conn.execute(
                            "UPDATE conversion_meta SET abstract = ? WHERE item_key = ? AND (abstract IS NULL OR abstract = '')",
                            (abstract, item_key),
                        )
                        if "abstract_source" in col_keys:
                            meta_conn.execute(
                                "UPDATE conversion_meta SET abstract_source = ? WHERE item_key = ? AND (abstract_source IS NULL OR abstract_source = '')",
                                (abstract_source, item_key),
                            )
                    if keywords and "keywords" in col_keys and not r["keywords"]:
                        meta_conn.execute(
                            "UPDATE conversion_meta SET keywords = ? WHERE item_key = ? AND (keywords IS NULL OR keywords = '')",
                            (json.dumps(keywords), item_key),
                        )
                    if parent_changed:
                        meta_conn.execute(
                            "UPDATE conversion_meta SET parent_item_key = ?, parent_item_type = ? "
                            "WHERE item_key = ?",
                            (parent_key, p_type, item_key),
                        )
                    meta_conn.commit()
            except Exception as meta_exc:
                logger.warning(
                    "Failed to update conversion_meta for %s: %s",
                    item_key,
                    meta_exc,
                )

            # 6. Item-level catalog
            try:
                generate_item_index_md(
                    bundle_dir,
                    item_key,
                    title,
                    r["converter_id"],
                    r["converter_version"],
                )
            except Exception as idx_exc:
                logger.warning(
                    "Failed to regenerate index.md for %s: %s",
                    item_key,
                    idx_exc,
                )

            updated += 1

        # Batch update updated_at for no-op skipped items in a single transaction
        if noop_skipped_keys and not dry_run:
            try:
                now_ts = sweep_started_at
                with _open_meta_db(cache_dir) as meta_conn:
                    meta_conn.executemany(
                        "UPDATE conversion_meta SET updated_at = ? WHERE item_key = ?",
                        [(now_ts, k) for k in noop_skipped_keys],
                    )
                    meta_conn.commit()
            except Exception as batch_exc:
                logger.debug("Failed to batch update updated_at for skipped items: %s", batch_exc)

    # 7. Batched root catalog regeneration
    if not dry_run and updated > 0:
        try:
            generate_root_index_md(cache_dir)
        except Exception as root_exc:
            logger.warning("Failed to regenerate root index.md: %s", root_exc)

    return {"total": total, "updated": updated, "skipped": skipped, "errored": errored}


def _parent_drift_keys(
    rows: list[sqlite3.Row],
    parent_map: Mapping[str, tuple[str | None, str | None]] | None,
    fts_path: Path,
) -> set[str]:
    """Return the bundle keys whose indexed parent linkage disagrees with Zotero.

    Two narrow signals are combined (never a full pass), and both require a live
    parent in ``parent_map``:

    1. Live drift: the attachment's live parent (or live parent type) differs from
       the linkage recorded in ``conversion_meta``.
    2. Chunk-meta drift: any ``chunk_meta`` row for the bundle carries a
       ``parent_item_key`` that differs from the live parent. This covers profiles
       where a full sync already backfilled ``conversion_meta.parent_item_key``
       while the chunk metadata (the active-scope join key) stayed stale.

    Keys absent from ``parent_map`` (trashed attachment, trashed parent, dangling
    parent, or a failed parent-map read) and live-standalone attachments
    (``(None, None)``) produce no drift signal, so their bundles are never
    dispatched and their stored linkage is never compared. Fail-open when the FTS
    database is missing or unreadable.
    """
    if not parent_map:
        return set()

    drift: set[str] = set()
    for r in rows:
        item_key = r["item_key"]
        live_parent, live_type = parent_map.get(item_key, (None, None))
        if not live_parent:
            continue
        if live_parent != (r["parent_item_key"] or "") or (
            live_type and live_type != (r["parent_item_type"] or "")
        ):
            drift.add(item_key)

    chunk_parents: dict[str, set[str]] = {}
    if not fts_path.exists():
        logger.debug(
            "FTS database missing at %s; skipping chunk_meta parent drift check.",
            fts_path,
        )
    else:
        try:
            with _open_fts_db(fts_path) as conn:
                for cm in conn.execute(
                    "SELECT DISTINCT item_key, parent_item_key FROM chunk_meta"
                ).fetchall():
                    chunk_parents.setdefault(cm["item_key"], set()).add(
                        cm["parent_item_key"] or ""
                    )
        except Exception as exc:
            logger.warning("Failed to read chunk_meta parent linkage: %s", exc)
            chunk_parents = {}

    for r in rows:
        item_key = r["item_key"]
        live_parent = parent_map.get(item_key, (None, None))[0]
        if not live_parent:
            continue
        if any(p != live_parent for p in chunk_parents.get(item_key, set())):
            drift.add(item_key)

    return drift


def sync_stale_metadata(
    zotero_dir: Path,
    dry_run: bool = False,
    sanitize_images: bool = False,
    store: VectorStore | None = None,
    cache_dir: Path | None = None,
) -> dict[str, int]:
    """Scan cached bundles and refresh any whose Zotero metadata diverged.

    Combines three staleness signals:

    1. Item timestamps: items whose ``clientDateModified``/``dateModified`` is newer
       than the bundle watermark (``COALESCE(updated_at, converted_at)``).
    2. Collection-catalog snapshot: Zotero records a collection rename only on the
       ``collections`` row, so renames are invisible to item timestamps. The
       ``{collection_key: name}`` catalog is persisted in ``conversion_meta.db``
       (``sync_state``) and diffed on every sweep. Renames and additions narrow the
       dispatch to the affected collections' members; deletions fall back to a full
       pass (Zotero tombstones the collection in ``deletedCollections`` while leaving
       its ``collectionItems`` rows behind, and a purge removes the catalog row), as
       does a first sweep on a library that already has collections or tombstones.
    3. Parent linkage drift: an attachment whose live Zotero parent (or live parent
       type) differs from ``conversion_meta``, or any of whose ``chunk_meta`` rows
       carries a ``parent_item_key`` that disagrees with the live parent, narrows the
       dispatch to exactly those bundles. Standalone attachments, trashed attachments,
       attachments with a trashed parent, and a failed parent-map read are never
       dispatched by this signal.

    ``text/note`` and ``text/zotero-metadata`` bundles are excluded: the underlying
    writer skips them, so dispatching them would repeat on every sweep forever.

    Args:
        zotero_dir: Root Zotero profile directory.
        dry_run: If True, previews changes without writing to disk or database.
        sanitize_images: If True, sanitizes legacy file:/// image links.
        store: Optional existing VectorStore instance for Chroma and FTS updates.
        cache_dir: Optional explicit markdown cache directory.

    Returns:
        Summary dict containing counts of total, updated, skipped, and errored items.
        When stale items are found, total reflects the count of dispatched items;
        when nothing is stale, total and skipped reflect the full count of checked
        cached bundles. In the fallback full pass, total reflects all
        ``conversion_meta`` rows, including the non-refreshable ``text/note`` and
        ``text/zotero-metadata`` rows that are counted under skipped.
    """
    if cache_dir is None:
        cache_dir = get_corpus_dir(zotero_dir)

    meta_db = cache_dir / "conversion_meta.db"
    if not meta_db.exists():
        return {"total": 0, "updated": 0, "skipped": 0, "errored": 0}

    with _open_meta_db(cache_dir) as conn:
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(conversion_meta)").fetchall()
        }
        if "updated_at" in cols:
            rows = conn.execute(
                "SELECT item_key, parent_item_key, parent_item_type, "
                "COALESCE(updated_at, converted_at) AS converted_at "
                "FROM conversion_meta "
                "WHERE content_type NOT IN ('text/note', 'text/zotero-metadata')"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT item_key, parent_item_key, parent_item_type, converted_at "
                "FROM conversion_meta "
                "WHERE content_type NOT IN ('text/note', 'text/zotero-metadata')"
            ).fetchall()

    if not rows:
        return {"total": 0, "updated": 0, "skipped": 0, "errored": 0}

    key_to_atts: dict[str, list[str]] = {}
    converted_map: dict[str, str] = {}
    for r in rows:
        target_key = r["parent_item_key"] or r["item_key"]
        key_to_atts.setdefault(target_key, []).append(r["item_key"])
        converted_map[r["item_key"]] = r["converted_at"]

    sqlite_path = zotero_dir / "zotero.sqlite"
    storage_dir = zotero_dir / "storage"
    if not sqlite_path.exists():
        return {"total": len(rows), "updated": 0, "skipped": len(rows), "errored": 0}

    db = ZoteroDB(sqlite_path, storage_dir)

    # Hold the (reentrant) refresh lock across the snapshot read, the dispatch, and
    # the snapshot commit so concurrent sweeps cannot both run and race the snapshot.
    with _REFRESH_LOCK:
        with _open_meta_db(cache_dir) as conn:
            stored_snapshot = _read_sync_state(conn, _SYNC_STATE_COLLECTIONS_KEY)
        stored_catalog = _parse_collection_snapshot(stored_snapshot)
        current_catalog = db.get_collection_catalog()

        full_pass = False
        catalog_keys: set[str] = set()
        if stored_catalog is None:
            # First sweep since the snapshot feature landed: self-heal pre-existing
            # collection drift once. An empty catalog needs no pass unless the library
            # carries collection tombstones (a collection may have been deleted before
            # the snapshot existed, leaving stale memberships on disk).
            full_pass = bool(current_catalog) or db.has_deleted_collections()
        elif set(stored_catalog) - set(current_catalog):
            # A collection left the catalog (a Zotero tombstone, or a full purge). Its
            # affected bundles cannot be resolved by membership any more, so re-derive
            # everything.
            full_pass = True
        else:
            changed_keys = {
                col_key
                for col_key, col_name in current_catalog.items()
                if stored_catalog.get(col_key) != col_name
            }
            if changed_keys:
                for member_key in db.get_member_item_keys(sorted(changed_keys)):
                    catalog_keys.update(key_to_atts.get(member_key, []))

        catalog_dirty = stored_catalog != current_catalog

        # Fail-open parent linkage probe: on any error the sweep proceeds with the
        # stored conversion_meta values and dispatches no parent-drift candidates.
        parent_map: dict[str, tuple[str | None, str | None]] | None
        try:
            parent_map = db.get_attachment_parent_map()
        except Exception as exc:
            logger.warning(
                "Failed to read attachment parent map; parent drift detection disabled: %s",
                exc,
            )
            parent_map = None

        target_keys: list[str] | None = None
        if not full_pass:
            fts_path = store.fts_path if store is not None else get_fts_db_path(zotero_dir)
            drift_keys = _parent_drift_keys(rows, parent_map, fts_path)
            if drift_keys:
                logger.info(
                    "Parent linkage drift detected for %d bundle(s); adding them to the dispatch.",
                    len(drift_keys),
                )
            stale_keys = (
                set(db.get_stale_item_keys(converted_map, key_to_atts))
                | catalog_keys
                | drift_keys
            )
            if not stale_keys:
                if catalog_dirty and not dry_run:
                    _write_collection_snapshot(cache_dir, current_catalog)
                return {
                    "total": len(rows),
                    "updated": 0,
                    "skipped": len(rows),
                    "errored": 0,
                }
            target_keys = sorted(stale_keys)

        res = refresh_bundle_frontmatter(
            zotero_dir=zotero_dir,
            target_keys=target_keys,
            dry_run=dry_run,
            sanitize_images=sanitize_images,
            store=store,
            cache_dir=cache_dir,
            parent_map=parent_map,
        )

        # Only advance the snapshot when nothing errored, so a partial pass retries.
        if catalog_dirty and not dry_run and not res.get("errored"):
            _write_collection_snapshot(cache_dir, current_catalog)

        return res
