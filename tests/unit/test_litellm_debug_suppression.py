"""Unit tests for LiteLLM diagnostic banner suppression."""

from unittest.mock import MagicMock, patch

import litellm

from zocrates.utils.litellm_runtime import suppress_litellm_debug_info


def test_suppress_litellm_debug_info_flips_flag_and_is_idempotent(monkeypatch):
    """Verify the helper flips suppress_debug_info from False to True and is idempotent."""
    monkeypatch.setattr(litellm, "suppress_debug_info", False, raising=False)
    assert litellm.suppress_debug_info is False

    suppress_litellm_debug_info()
    assert litellm.suppress_debug_info is True

    suppress_litellm_debug_info()
    assert litellm.suppress_debug_info is True


def test_openrouter_embedding_path_suppresses_litellm_debug_info(monkeypatch):
    """Verify the cloud embedding call path invokes the suppression helper.

    The global flag is reset to False before the call and monkeypatch restores
    the pre-test value on teardown so no global state leaks.
    """
    from zocrates.rag.embeddings import OpenRouterEmbedder

    monkeypatch.setattr(litellm, "suppress_debug_info", False, raising=False)

    mock_response = MagicMock()
    mock_response.data = [{"embedding": [0.1, 0.2, 0.3]}]

    with (
        patch("zocrates.config.load_zocrates_config", return_value={}),
        patch("litellm.embedding", return_value=mock_response),
    ):
        embedder = OpenRouterEmbedder(
            model_name="openrouter/nvidia/nemotron-3.5-embed-1b:free",
            dimension=3,
            api_key="dummy_key",
        )
        assert litellm.suppress_debug_info is False
        result = embedder(["sample text"])

    assert result == [[0.1, 0.2, 0.3]]
    assert litellm.suppress_debug_info is True
