"""Unit tests for standalone image attachment ingestion.

Covers the VLM-backed image converter, converter-chain precedence, the
resulting bundle chunking (frontmatter + figure chunks), and the chat-chip
inline description resolution.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zocrates.rag.chunker import chunk_markdown
from zocrates.rag.document_converters import ImageVlmConverter
from zocrates.rag.document_processor import DocumentProcessor


def _make_image(tmp_path: Path, name: str = "figure.png") -> Path:
    """Create a minimal placeholder image file on disk."""
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPIXELS")
    return path


def _mock_captioner(
    enabled: bool = True,
    caption: str | None = "**Type**: Line Plot",
    failure_reason: str | None = None,
):
    """Build a patched VLMCaptioner instance for conversion tests."""
    instance = MagicMock()
    instance.enabled = enabled
    instance.model = "test/model"
    model = "test/model" if (caption or failure_reason == "decorative") else ""
    instance.caption_image_detailed.return_value = (
        caption,
        model,
        "vlm_remote",
        failure_reason,
    )
    return instance


class TestImageVlmConverterSupports:
    """Verify the supports() contract for image attachments."""

    def test_supports_image_mime_types(self) -> None:
        converter = ImageVlmConverter()
        assert converter.supports("image/png", Path("x.png"))
        assert converter.supports("image/jpeg", Path("x.jpeg"))

    def test_supports_image_extensions_without_mime(self) -> None:
        converter = ImageVlmConverter()
        assert converter.supports("", Path("photo.webp"))
        assert converter.supports("application/octet-stream", Path("scan.tiff"))

    def test_does_not_claim_documents(self) -> None:
        converter = ImageVlmConverter()
        assert not converter.supports("application/pdf", Path("paper.pdf"))
        assert not converter.supports("text/markdown", Path("note.md"))


class TestImageVlmConverterConvert:
    """Verify the converter output, asset copy, and failure reporting."""

    def test_converts_to_figure_block_with_synthetic_caption(self, tmp_path: Path) -> None:
        image = _make_image(tmp_path)
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()

        with patch(
            "zocrates.rag.vlm_captioner.VLMCaptioner",
            return_value=_mock_captioner(),
        ):
            markdown = ImageVlmConverter().convert(
                "ATTKEY", image, "image/png", bundle_dir
            )

        assert markdown is not None
        assert '<figure data-type="image"' in markdown
        assert "![figure](images/figure.png)" in markdown
        assert "<synthetic_caption" in markdown
        assert "**Type**: Line Plot" in markdown
        assert (bundle_dir / "images" / "figure.png").exists()

    def test_disabled_vlm_reports_explicit_failure(self, tmp_path: Path) -> None:
        image = _make_image(tmp_path)
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        converter = ImageVlmConverter()

        with patch(
            "zocrates.rag.vlm_captioner.VLMCaptioner",
            return_value=_mock_captioner(enabled=False),
        ):
            result = converter.convert("ATTKEY", image, "image/png", bundle_dir)

        assert result is None
        error = converter.get_error("ATTKEY")
        assert error and "disabled" in error.lower()

    def test_decorative_image_reports_explicit_failure(self, tmp_path: Path) -> None:
        image = _make_image(tmp_path)
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        converter = ImageVlmConverter()

        with patch(
            "zocrates.rag.vlm_captioner.VLMCaptioner",
            return_value=_mock_captioner(caption=None, failure_reason="decorative"),
        ):
            result = converter.convert("ATTKEY", image, "image/png", bundle_dir)

        assert result is None
        error = converter.get_error("ATTKEY")
        assert error and "classified" in error.lower()
        # Copied asset is cleaned up when the conversion fails.
        assert not (bundle_dir / "images" / "figure.png").exists()

    def test_vlm_call_failure_reports_distinct_reason(self, tmp_path: Path) -> None:
        image = _make_image(tmp_path)
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        converter = ImageVlmConverter()

        with patch(
            "zocrates.rag.vlm_captioner.VLMCaptioner",
            return_value=_mock_captioner(caption=None, failure_reason="failed"),
        ):
            result = converter.convert("ATTKEY", image, "image/png", bundle_dir)

        assert result is None
        error = converter.get_error("ATTKEY")
        assert error and "captioning failed" in error.lower()
        assert "decorative" not in error.lower()

    def test_escapes_alt_text_brackets_and_model_attribute_quote(self, tmp_path: Path) -> None:
        image = _make_image(tmp_path, name="plot [v2] (final).png")
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        captioner = _mock_captioner(caption="**Type**: Plot")
        captioner.caption_image_detailed.return_value = (
            "**Type**: Plot",
            'vendor/model" onload="x',
            "vlm_remote",
            None,
        )

        with patch(
            "zocrates.rag.vlm_captioner.VLMCaptioner",
            return_value=captioner,
        ):
            markdown = ImageVlmConverter().convert(
                "ATTKEY", image, "image/png", bundle_dir
            )

        assert markdown is not None
        alt_line = next(line for line in markdown.splitlines() if line.startswith("!["))
        assert alt_line == "![plot v2 final](images/plot_v2_final_.png)"
        assert alt_line.count("[") == 1
        assert alt_line.count("]") == 1
        assert 'data-model="vendor/model&quot; onload=&quot;x"' in markdown
        assert 'data-model="vendor/model" onload=' not in markdown


class TestImageConverterPrecedence:
    """Verify images bypass the active converter and the MarkItDown catch-all."""

    def test_image_resolves_to_vlm_converter(self, tmp_path: Path) -> None:
        processor = DocumentProcessor(cache_dir=tmp_path / "corpus")
        resolved = processor._resolve_converter("image/png", Path("figure.png"))
        assert resolved is not None
        assert resolved.converter_id == "vlm_image"

    def test_image_wins_even_with_active_converter(self, tmp_path: Path) -> None:
        processor = DocumentProcessor(
            cache_dir=tmp_path / "corpus", document_converter_id="markitdown"
        )
        resolved = processor._resolve_converter("image/jpeg", Path("figure.jpg"))
        assert resolved is not None
        assert resolved.converter_id == "vlm_image"

    def test_pdf_still_resolves_to_document_converter(self, tmp_path: Path) -> None:
        processor = DocumentProcessor(cache_dir=tmp_path / "corpus")
        resolved = processor._resolve_converter("application/pdf", Path("paper.pdf"))
        assert resolved is not None
        assert resolved.converter_id != "vlm_image"

    def test_is_image_attachment_matches_explicit_entry_points(self) -> None:
        """Explicit engine requests (batch/convert) detect images the same way."""
        from zocrates.rag.document_converters import is_image_attachment

        assert is_image_attachment("image/png", Path("x.png"))
        assert is_image_attachment("", Path("x.jpg"))
        assert is_image_attachment("image/jpeg", None) is False
        assert is_image_attachment("application/pdf", Path("p.pdf")) is False
        # Normalized MIME and generic MIME fallback.
        assert is_image_attachment("IMAGE/PNG", Path("x.png"))
        assert is_image_attachment("application/octet-stream", Path("x.png"))
        # An explicit non-image MIME wins over the file extension.
        assert is_image_attachment("application/zip", Path("archive.png")) is False
        # Unsupported image subtypes are not claimed.
        assert is_image_attachment("image/jpg", Path("x.jpg")) is False


class TestImageBundleChunking:
    """Verify an image bundle yields exactly a frontmatter and a figure chunk."""

    def test_frontmatter_and_figure_chunks(self) -> None:
        document = (
            "---\n"
            'title: "Figure attachment"\n'
            'content_type: "image/png"\n'
            "---\n"
            '<figure data-type="image" data-id="f1">\n'
            "![figure](images/figure.png)\n"
            '<synthetic_caption data-source="vlm_standalone">\n'
            "**Type**: Line Plot\n"
            "**Takeaway**: Latency drops with batch size.\n"
            "</synthetic_caption>\n"
            "</figure>"
        )
        chunks = chunk_markdown(document, max_chars=1200, overlap_chars=100)
        chunk_types = [c.chunk_type for c in chunks]
        assert chunk_types == ["frontmatter", "figure"]
        assert "Latency drops with batch size" in chunks[1].text


class TestImageChipInlineContext:
    """Verify selected image attachments inline their VLM description."""

    def test_inline_description_resolved_and_rendered(self, tmp_path: Path) -> None:
        from zocrates.agents.common.prompts import (
            format_active_items,
            resolve_image_attachment_inline,
        )

        cache_dir = tmp_path / "corpus"
        bundle_dir = cache_dir / "ATTKEY"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "document.md").write_text(
            "---\n"
            'title: "Scan"\n'
            "---\n"
            '<figure data-type="image">\n'
            "![scan](images/scan.png)\n"
            '<synthetic_caption data-source="vlm_standalone">\n'
            "**Type**: Microscopy Panel\n"
            "</synthetic_caption>\n"
            "</figure>",
            encoding="utf-8",
        )

        syncer = SimpleNamespace(
            processor=SimpleNamespace(
                _cache_dir=cache_dir,
                get_metadata=lambda key: {
                    "content_type": "image/png",
                    "converter_id": "vlm_image",
                },
            )
        )

        inline = resolve_image_attachment_inline(syncer, "ATTKEY")
        assert inline == "**Type**: Microscopy Panel"

        rendered = format_active_items(
            [{"item_key": "ATTKEY", "title": "Scan", "inline_text": inline}],
            include_keys=False,
        )
        assert "- Title: \"Scan\"" in rendered
        assert "> **Type**: Microscopy Panel" in rendered

    def test_non_image_bundle_not_inlined(self, tmp_path: Path) -> None:
        from zocrates.agents.common.prompts import resolve_image_attachment_inline

        syncer = SimpleNamespace(
            processor=SimpleNamespace(
                _cache_dir=tmp_path,
                get_metadata=lambda key: {"content_type": "application/pdf"},
            )
        )
        assert resolve_image_attachment_inline(syncer, "PDFKEY") is None

    def test_image_attachment_with_child_note_keeps_inline_description(
        self, tmp_path: Path
    ) -> None:
        from zocrates.agents.common.prompts import resolve_active_item_entry

        cache_dir = tmp_path / "corpus"
        bundle_dir = cache_dir / "ATTIMG"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "document.md").write_text(
            "---\n"
            'title: "Scan"\n'
            "---\n"
            '<figure data-type="image">\n'
            "![scan](images/scan.png)\n"
            '<synthetic_caption data-source="vlm_standalone">\n'
            "**Type**: Gel Blot\n"
            "</synthetic_caption>\n"
            "</figure>",
            encoding="utf-8",
        )
        item_obj = SimpleNamespace(item_id=1, title="Scan", year=None)
        note = SimpleNamespace(
            note_key="NOTE1", title="Note", note_html="<p>short note</p>"
        )
        db = SimpleNamespace(
            get_item_by_key=lambda key: item_obj,
            get_attachments=lambda item_id: [],
            get_notes_for_item=lambda item_id: [note],
        )
        syncer = SimpleNamespace(
            db=db,
            processor=SimpleNamespace(
                _cache_dir=cache_dir,
                get_metadata=lambda key: {
                    "content_type": "image/png",
                    "converter_id": "vlm_image",
                },
            ),
        )

        entry = resolve_active_item_entry(syncer, "ATTIMG", title="Scan")

        assert entry.get("children")
        assert entry["inline_text"] == "**Type**: Gel Blot"

    def test_legacy_non_vlm_image_bundle_not_inlined(self, tmp_path: Path) -> None:
        from zocrates.agents.common.prompts import resolve_image_attachment_inline

        cache_dir = tmp_path / "corpus"
        bundle_dir = cache_dir / "LEGACYIMG"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "document.md").write_text(
            '<figure data-type="image">\n'
            "![scan](images/scan.png)\n"
            "<synthetic_caption>old caption</synthetic_caption>\n"
            "</figure>",
            encoding="utf-8",
        )
        syncer = SimpleNamespace(
            processor=SimpleNamespace(
                _cache_dir=cache_dir,
                get_metadata=lambda key: {
                    "content_type": "image/png",
                    "converter_id": "markitdown",
                },
            )
        )
        assert resolve_image_attachment_inline(syncer, "LEGACYIMG") is None

    def test_vlm_bundle_without_synthetic_caption_not_inlined(self, tmp_path: Path) -> None:
        from zocrates.agents.common.prompts import resolve_image_attachment_inline

        cache_dir = tmp_path / "corpus"
        bundle_dir = cache_dir / "NOCAPTION"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "document.md").write_text(
            "---\ntitle: Scan\n---\n# Heading\n![scan](images/scan.png)\n",
            encoding="utf-8",
        )
        syncer = SimpleNamespace(
            processor=SimpleNamespace(
                _cache_dir=cache_dir,
                get_metadata=lambda key: {
                    "content_type": "image/png",
                    "converter_id": "vlm_image",
                },
            )
        )
        assert resolve_image_attachment_inline(syncer, "NOCAPTION") is None

    def test_figure_description_cap_never_exceeds_max(self) -> None:
        from zocrates.agents.common.prompts import (
            INLINE_DESCRIPTION_MAX_CHARS,
            _extract_figure_description,
        )

        long_caption = "A" * (INLINE_DESCRIPTION_MAX_CHARS + 50)
        truncated = _extract_figure_description(
            f"<synthetic_caption>{long_caption}</synthetic_caption>"
        )
        assert truncated is not None
        assert len(truncated) <= INLINE_DESCRIPTION_MAX_CHARS
        assert truncated.endswith("\u2026")

        exact_caption = "B" * INLINE_DESCRIPTION_MAX_CHARS
        exact = _extract_figure_description(
            f"<synthetic_caption>{exact_caption}</synthetic_caption>"
        )
        assert exact is not None
        assert len(exact) == INLINE_DESCRIPTION_MAX_CHARS
        assert not exact.endswith("\u2026")


class TestMalformedImageConversion:
    """Verify a real unreadable image records a conversion failure row."""

    def test_malformed_image_records_vlm_image_failure(self, tmp_path: Path) -> None:
        image = tmp_path / "broken.png"
        image.write_bytes(b"definitely not a png image")
        processor = DocumentProcessor(cache_dir=tmp_path / "corpus")

        with (
            patch("zocrates.rag.vlm_captioner.get_enable_vlm_captioning", return_value=True),
            patch("zocrates.rag.vlm_captioner.get_vlm_captioning_provider", return_value="openrouter"),
            patch("zocrates.rag.vlm_captioner.get_vlm_captioning_model", return_value="openrouter/test-vl"),
            patch("zocrates.rag.vlm_captioner.get_vlm_captioning_backup_model", return_value=""),
            patch("zocrates.rag.vlm_captioner.get_vlm_captioning_local_model", return_value=""),
            patch("zocrates.rag.vlm_captioner.get_vlm_max_images_per_doc", return_value=3),
            patch("zocrates.rag.vlm_captioner.get_vlm_timeout_seconds", return_value=5),
            patch("zocrates.rag.vlm_captioner.get_secure_api_key", return_value="sk-test-key"),
            patch("zocrates.rag.vlm_captioner.litellm.completion") as mock_completion,
        ):
            result = processor.get_or_convert("BROKEN_IMG", image, "image/png")

        assert result is None
        mock_completion.assert_not_called()
        failures = processor.get_failures("BROKEN_IMG")
        assert "vlm_image" in failures
        assert "captioning failed" in failures["vlm_image"]["error_message"].lower()
