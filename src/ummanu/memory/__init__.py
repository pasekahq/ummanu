"""Bounded memory-plane helpers."""

# The embedding model used when the environment names none. It lives here, not in `memory_service`, so
# `ummanu upgrade` can bind a running service to it without importing the embedding stack.
DEFAULT_MODEL = "intfloat/multilingual-e5-large"
