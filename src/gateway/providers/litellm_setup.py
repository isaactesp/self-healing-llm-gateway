"""LiteLLM, set up the way the gateway needs it. Import it from here instead of directly."""

import os

# Without this LiteLLM downloads its price list from GitHub every time it is imported.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm  # noqa: E402

litellm.suppress_debug_info = True

__all__ = ["litellm"]
