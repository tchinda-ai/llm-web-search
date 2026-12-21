"""
core/config.py — centralised environment variable resolution.

Imported by every core sub-module. Neither app.py nor api.py should read
os.environ directly — they always get values through this module.
"""

import os

NVIDIA_API_KEY: str = os.environ.get("NVIDIA_API_KEY", "")
NVIDIA_MODEL: str = os.environ.get("NVIDIA_MODEL", "qwen/qwen4-35b-a3b")
_DEFAULT_FALLBACK_MODELS: str = (
    "nvidia/nemotron-3.5-lightning-30b-a3b,"
    "minimaxai/minimax-m3.1-flash,"
    "google/gemma-3-12b-it"
)
NVIDIA_FALLBACK_MODELS: list[str] = [
    m.strip()
    for m in os.environ.get("NVIDIA_FALLBACK_MODELS", _DEFAULT_FALLBACK_MODELS).split(",")
    if m.strip()
]
SEARXNG_URL: str = os.environ.get("SEARXNG_URL", "http://localhost:8080")
SERPER_API_KEY: str = os.environ.get("SERPER_API_KEY", "")
SEARCH_PROVIDER: str = os.environ.get("SEARCH_PROVIDER", "auto").strip().lower()
