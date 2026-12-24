"""Regression tests for note ingestion when the note owns child attachments."""

import sqlite3
from pathlib import Path

from tests.unit.test_note_bundle_startup_sweep import _add_zotero_note
from tests.unit.test_note_item_pane_status import (  # noqa: F401
    _get_status,
    _post_ingest,
    _update_note,
    client,
    note_env,
    reset_sse_app_status,
)


def _add_child_attachment(
    sqlite_path: Path,
    item_id: int,
    key: str,
    parent_item_id: int,
    content_type: str = "image/jpeg",
    path: str = "storage:image.jpg",
) -> None:
    with sqlite3.connect(str(sqlite_path)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO items (itemID, itemTypeID, key) VALUES (?, 2, ?)",
            (item_id, key),
        )
        conn.execute(
            "INSERT OR REPLACE INTO itemAttachments (itemID, parentItemID, contentType, path) "
            "VALUES (?, ?, ?, ?)",
            (item_id, parent_item_id, content_type, path),
        )
        conn.commit()


def test_ingest_note_with_child_attachment_processes_note(client, note_env) -> None:
    syncer, cache_dir, sqlite_path, store = note_env
    _add_zotero_note(sqlite_path, 10, "NOTE_WITH_ATT", "Note With Image", "<p>Note body.</p>")
    _add_child_attachment(sqlite_path, 110, "NOTE_CHILD_ATT", parent_item_id=10)
    att_dir = sqlite_path.parent / "storage" / "NOTE_CHILD_ATT"
    att_dir.mkdir(parents=True)
    (att_dir / "image.jpg").write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    result = _post_ingest(client, syncer, ["NOTE_WITH_ATT"])
    assert result["results"]["NOTE_WITH_ATT"] == "processed"

    status = _get_status(client, syncer, "NOTE_WITH_ATT")
    assert status["note_state"] == "indexed"
    assert status["metadata"]["converter_id"] == "zotero_note_converter"

    assert not store.is_ingested("NOTE_CHILD_ATT")
    assert not (cache_dir / "NOTE_CHILD_ATT").exists()
    assert syncer.processor.get_metadata("NOTE_CHILD_ATT") is None

    _update_note(sqlite_path, 10, "note", "<p>Edited note body.</p>")
    refreshed = _post_ingest(client, syncer, ["NOTE_WITH_ATT"])
    assert refreshed["results"]["NOTE_WITH_ATT"] == "processed"
    assert _get_status(client, syncer, "NOTE_WITH_ATT")["note_state"] == "indexed"
