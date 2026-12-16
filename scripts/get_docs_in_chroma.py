"""Diagnostic script: display documents indexed in a Chroma collection.

Connects directly to a ChromaDB persistent store and prints a tabular summary of
every ingested document showing item key, item ID, content type, chunk count, and
title. With ``--check-parents`` it also verifies, per bundle, that the chunk-level
``parent_item_key`` metadata stored in Chroma and in the SQLite FTS5 ``chunk_meta``
table matches the live Zotero parent linkage (``itemAttachments.parentItemID``),
using the same three-state semantics as ``ZoteroDB.get_attachment_parent_map()``.

Usage::

    # Defaults: uses --zotero-data-dir (or $ZOTERO_DATA_DIR) and the collection
    # with the most indexed chunks.
    uv run python scripts/get_docs_in_chroma.py --zotero-data-dir "/path/to/Zotero profile"

    uv run python scripts/get_docs_in_chroma.py --zotero-data-dir "..." --collection zotero_library_...

    uv run python scripts/get_docs_in_chroma.py --zotero-data-dir "..." --check-parents

    # Explicit individual paths override the profile derivation:
    uv run python scripts/get_docs_in_chroma.py \
        --chroma-path /path/zocrates-data/chroma \
        --fts-path /path/zocrates-data/fts_index.db \
        --zotero-sqlite /path/zotero.sqlite
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import chromadb


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return bool(row)


def resolve_paths(args: argparse.Namespace) -> dict[str, Path | None]:
    """Resolve chroma/fts/zotero-sqlite paths from a Zotero data dir or overrides."""
    data_dir_arg = args.zotero_data_dir or os.environ.get("ZOTERO_DATA_DIR")
    data_dir = Path(data_dir_arg).expanduser() if data_dir_arg else None

    chroma_path = (
        Path(args.chroma_path).expanduser()
        if args.chroma_path
        else (data_dir / "zocrates-data" / "chroma" if data_dir else None)
    )
    fts_path = (
        Path(args.fts_path).expanduser()
        if args.fts_path
        else (data_dir / "zocrates-data" / "fts_index.db" if data_dir else None)
    )
    zotero_sqlite = (
        Path(args.zotero_sqlite).expanduser()
        if args.zotero_sqlite
        else (data_dir / "zotero.sqlite" if data_dir else None)
    )
    return {
        "chroma": chroma_path,
        "fts": fts_path,
        "zotero_sqlite": zotero_sqlite,
    }


def select_collection(client: chromadb.PersistentClient, name: str | None):
    """Return the requested collection, or the one with the most chunks."""
    collections = list(client.list_collections())
    if not collections:
        sys.exit("No Chroma collections found in the store.")

    if name:
        for c in collections:
            if c.name == name:
                return client.get_collection(name)
        available = ", ".join(sorted(c.name for c in collections))
        sys.exit(f"Collection '{name}' not found. Available: {available}")

    best, best_count = None, -1
    for c in collections:
        count = client.get_collection(c.name).count()
        if count > best_count:
            best, best_count = c, count
    print(f"(auto-selected collection: {best.name} with {best_count} chunks)")
    return client.get_collection(best.name)


def load_live_parent_map(sqlite_path: Path | None) -> dict[str, tuple[str | None, str | None]]:
    """Return ``{attachment_key: (parent_key, parent_type)}`` from zotero.sqlite.

    Three-state contract: parented ``(key, type)``; genuinely standalone
    ``(None, None)``; absent from the mapping when unknown (trashed attachment,
    trashed parent, dangling parentItemID, or unavailable schema).
    """
    if not sqlite_path or not Path(sqlite_path).exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        print(f"SQLite open warning: {exc}")
        return {}
    try:
        if not _table_exists(conn, "itemAttachments"):
            return {}
        has_deleted = _table_exists(conn, "deletedItems")
        has_types = _table_exists(conn, "itemTypes")
        att_del = (
            "AND i.itemID NOT IN (SELECT itemID FROM deletedItems)" if has_deleted else ""
        )
        parent_del = (
            "AND (ia.parentItemID IS NULL OR ia.parentItemID NOT IN (SELECT itemID FROM deletedItems))"
            if has_deleted
            else ""
        )
        type_join = (
            "LEFT JOIN itemTypes pt ON pt.itemTypeID = parentItem.itemTypeID"
            if has_types
            else ""
        )
        parent_type_col = "pt.typeName AS parent_type" if has_types else "NULL AS parent_type"
        rows = conn.execute(
            f"""
            SELECT i.key AS attachment_key,
                   ia.parentItemID AS parent_item_id,
                   parentItem.key AS parent_key,
                   {parent_type_col}
            FROM items i
            JOIN itemAttachments ia ON i.itemID = ia.itemID
            LEFT JOIN items parentItem ON ia.parentItemID = parentItem.itemID
            {type_join}
            WHERE 1=1
              {att_del}
              {parent_del}
            """
        ).fetchall()
    finally:
        conn.close()

    parent_map: dict[str, tuple[str | None, str | None]] = {}
    for row in rows:
        key = row["attachment_key"]
        if not key:
            continue
        if row["parent_item_id"] is not None and not row["parent_key"]:
            # Dangling parentItemID: unknown, omit.
            continue
        parent_key = row["parent_key"] or None
        parent_map[str(key)] = (parent_key, row["parent_type"] if parent_key else None)
    return parent_map


def load_fts_parents(fts_path: Path | None) -> tuple[dict[str, set[str]], dict[str, int]]:
    """Return ``({item_key: {parent_item_key, ...}}, {item_key: chunk_count})``."""
    parents: dict[str, set[str]] = defaultdict(set)
    counts: dict[str, int] = defaultdict(int)
    if not fts_path or not Path(fts_path).exists():
        return parents, counts
    try:
        conn = sqlite3.connect(f"file:{fts_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT item_key, parent_item_key FROM chunk_meta"):
            parents[row["item_key"]].add(row["parent_item_key"] or "")
            counts[row["item_key"]] += 1
        conn.close()
    except sqlite3.Error as exc:
        print(f"FTS chunk_meta warning: {exc}")
    return parents, counts


def link_status(
    key: str,
    is_note: bool,
    content_type: str,
    chroma_parents: set[str],
    fts_parents: set[str],
    live_map: dict[str, tuple[str | None, str | None]],
    fts_checked: bool = True,
) -> tuple[str, str]:
    """Return ``(status, expected_live_parent)`` for one bundle."""
    live = live_map.get(key)
    if live is None:
        if is_note:
            return "NOTE", ""
        if content_type == "text/zotero-metadata":
            return "METADATA", ""
        return "UNKNOWN", ""
    live_parent = live[0]
    if not live_parent:
        ok = chroma_parents == {""} and (
            not fts_checked or not fts_parents or fts_parents == {""}
        )
        return ("STANDALONE" if ok else "MISMATCH"), ""
    ok = chroma_parents == {live_parent} and (
        not fts_checked or fts_parents == {live_parent}
    )
    return ("OK" if ok else "MISMATCH"), live_parent


def _fmt_set(values: set[str]) -> str:
    if not values:
        return "-"
    return ",".join(sorted(repr(v) for v in values))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List documents indexed in a Zocrates Chroma collection and optionally verify parent linkage."
    )
    parser.add_argument(
        "--zotero-data-dir",
        help="Zotero data directory (defaults to $ZOTERO_DATA_DIR). Derives "
        "zocrates-data/chroma, zocrates-data/fts_index.db and zotero.sqlite.",
    )
    parser.add_argument("--chroma-path", help="Explicit path to zocrates-data/chroma")
    parser.add_argument("--fts-path", help="Explicit path to fts_index.db")
    parser.add_argument("--zotero-sqlite", help="Explicit path to zotero.sqlite")
    parser.add_argument(
        "--collection",
        help="Chroma collection name (default: collection with the most indexed chunks)",
    )
    parser.add_argument(
        "--check-parents",
        action="store_true",
        help="Verify chunk-level parent_item_key metadata in Chroma and FTS chunk_meta against live Zotero parent linkage",
    )
    args = parser.parse_args(argv)

    paths = resolve_paths(args)
    if not paths["chroma"]:
        parser.error(
            "Provide --zotero-data-dir (or set $ZOTERO_DATA_DIR), or explicit --chroma-path"
        )
    if not paths["chroma"].exists():
        sys.exit(f"Chroma path does not exist: {paths['chroma']}")

    client = chromadb.PersistentClient(path=str(paths["chroma"]))
    col = select_collection(client, args.collection)

    all_data = col.get(include=["metadatas"])
    metas = all_data["metadatas"]

    items_map: dict[str, dict] = {}
    chroma_parents: dict[str, set[str]] = defaultdict(set)
    is_note_map: dict[str, bool] = {}
    for m in metas:
        key = m.get("item_key", "Unknown")
        is_note = bool(m.get("is_note", False))
        is_note_map[key] = is_note_map.get(key, False) or is_note
        chroma_parents[key].add(m.get("parent_item_key", "") or "")
        info = items_map.get(key)
        if info is None:
            items_map[key] = {
                "item_id": m.get("item_id", 0),
                "title": m.get("document_title", "") or "",
                "content_type": m.get(
                    "content_type", "note" if is_note else "pdf/html"
                ),
                "chunk_count": 1,
            }
        else:
            info["chunk_count"] += 1
            if not info["title"] and m.get("document_title"):
                info["title"] = m["document_title"]

    # Enrich missing titles/item ids from zotero.sqlite when available
    zotero_sqlite = paths["zotero_sqlite"]
    if zotero_sqlite and Path(zotero_sqlite).exists():
        try:
            conn = sqlite3.connect(f"file:{zotero_sqlite}?mode=ro", uri=True)
            cursor = conn.cursor()
            for key, info in items_map.items():
                if not info["title"] or info["title"] == "No Title":
                    cursor.execute(
                        """
                        SELECT v.value
                        FROM items i
                        JOIN itemData id ON i.itemID = id.itemID
                        JOIN itemDataValues v ON v.valueID = id.valueID
                        JOIN fields f ON id.fieldID = f.fieldID
                        WHERE i.key = ? AND f.fieldName = 'title'
                        """,
                        (key,),
                    )
                    row = cursor.fetchone()
                    if row and row[0]:
                        info["title"] = row[0]
                    else:
                        cursor.execute("SELECT itemID FROM items WHERE key = ?", (key,))
                        i_row = cursor.fetchone()
                        if i_row:
                            info["item_id"] = i_row[0]
            conn.close()
        except sqlite3.Error as exc:
            print(f"SQLite title lookup warning: {exc}")

    check_parents = args.check_parents
    live_map: dict[str, tuple[str | None, str | None]] = {}
    fts_parents: dict[str, set[str]] = defaultdict(set)
    fts_counts: dict[str, int] = defaultdict(int)
    fts_checked = bool(paths["fts"] and Path(paths["fts"]).exists())
    if check_parents:
        live_map = load_live_parent_map(zotero_sqlite)
        if fts_checked:
            fts_parents, fts_counts = load_fts_parents(paths["fts"])
        else:
            print("Parent check warning: FTS index unavailable; checking Chroma metadata only.")
        if not live_map:
            print("Parent check warning: live Zotero parent map unavailable; statuses will be UNKNOWN.")

    header = f"{'#':<3} | {'Item Key':<10} | {'Item ID':<8} | {'Type':<10} | {'Chunks':<6} | {'Title'}"
    if check_parents:
        header += f" | {'Live Parent':<11} | {'Chroma Parent':<15} | {'FTS Parent':<15} | {'Link'}"
    print(f"=== PROCESSED DOCUMENTS IN CHROMA DB ({col.name}) ===")
    print(header)
    print("-" * len(header))

    status_counts: dict[str, int] = defaultdict(int)
    mismatches: list[str] = []
    sorted_items = sorted(items_map.items(), key=lambda x: (x[1]["item_id"], x[0]))
    for idx, (key, info) in enumerate(sorted_items, 1):
        title = info["title"] if info["title"] else "(No Title / Note)"
        line = (
            f"{idx:<3} | {key:<10} | {info['item_id']:<8} | {info['content_type']:<10} | "
            f"{info['chunk_count']:<6} | {title}"
        )
        if check_parents:
            status, expected = link_status(
                key,
                is_note_map.get(key, False),
                info["content_type"],
                chroma_parents[key],
                fts_parents.get(key, set()),
                live_map,
                fts_checked,
            )
            status_counts[status] += 1
            if status == "MISMATCH":
                mismatches.append(key)
            fts_total = fts_counts.get(key, 0)
            fts_note = "" if fts_total == info["chunk_count"] else f" fts={fts_total}"
            fts_cell = f"{_fmt_set(fts_parents.get(key, set()))}{fts_note}" if fts_total else "-"
            line += (
                f" | {(expected or '-'):<11} | {_fmt_set(chroma_parents[key]):<15}"
                f" | {fts_cell:<15} | {status}"
            )
        print(line)

    if check_parents:
        print("\n=== PARENT LINKAGE SUMMARY ===")
        print(f"Bundles checked: {len(items_map)} | Chroma chunks: {sum(i['chunk_count'] for i in items_map.values())}")
        for status in ("OK", "STANDALONE", "MISMATCH", "NOTE", "METADATA", "UNKNOWN"):
            if status_counts.get(status):
                print(f"  {status:<11} {status_counts[status]}")
        if mismatches:
            print(f"Mismatched bundles: {', '.join(mismatches)}")
        else:
            print("Mismatched bundles: none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
