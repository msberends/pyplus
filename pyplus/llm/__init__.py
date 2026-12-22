"""Optional, user-configured LLM assistant (off by default, suggest-only).

Separate from ``pyplus.ml``: the ML layer stays local and explainable. This
package talks to an external (OpenAI, Anthropic) or self-hosted (Ollama) model
only on an explicit user action, and its output is only ever a draft the user
reviews and saves themselves.
"""
