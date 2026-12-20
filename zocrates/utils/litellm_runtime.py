"""LiteLLM runtime configuration helpers.

LiteLLM prints diagnostic banners such as
``Provider List: https://docs.litellm.ai/docs/providers`` directly to stdout
when it encounters a model slug it cannot map to a known provider (for
example during embedding success logging or provider error mapping). These
banners are informational only and pollute backend logs, so they are
disabled globally at each LiteLLM entrypoint.
"""


def suppress_litellm_debug_info() -> None:
    """Disable LiteLLM's direct stdout provider-list/help debug banners.

    Sets ``litellm.suppress_debug_info = True``, which suppresses the
    diagnostic provider-list and help text LiteLLM prints to stdout when a
    model slug is unrecognized. Diagnostic output only; no functional
    behavior changes. Safe to call repeatedly (idempotent).
    """
    import litellm

    litellm.suppress_debug_info = True
