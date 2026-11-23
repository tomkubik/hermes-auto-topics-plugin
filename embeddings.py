"""Local CPU-only ONNX text embedder via fastembed (graceful fail-open)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger("hermes.plugins.auto_topics")

DEFAULT_MODEL_NAME = "BAAI/bge-small-en-v1.5"


class LocalEmbedder:
    """Lazy-loaded CPU ONNX embedder.

    Uses fastembed (~25-33 MB quantized ONNX model, CPU-only, no PyTorch).
    Fails open to ``None`` if fastembed/onnxruntime is unavailable or fails
    to load, allowing the router to fall back cleanly to ``ctx.llm``.
    """

    def __init__(self, cache_dir: Path, model_name: str = DEFAULT_MODEL_NAME):
        self.cache_dir = Path(cache_dir)
        self.model_name = model_name
        self._lock = threading.Lock()
        self._model = None
        self._failed = False
        self._fail_reason = ""

    @property
    def is_available(self) -> bool:
        if self._failed:
            return False
        if self._model is not None:
            return True
        try:
            import fastembed  # type: ignore[import-not-found]  # noqa: F401
            return True
        except Exception as exc:
            self._failed = True
            self._fail_reason = str(exc)
            return False

    @property
    def status_text(self) -> str:
        if self._model is not None:
            return f"ready ({self.model_name})"
        if self._failed:
            return f"unavailable ({self._fail_reason or 'import failed'})"
        return f"lazy ({self.model_name})"

    def _ensure_loaded(self):
        if self._model is not None:
            return self._model
        if self._failed:
            return None
        with self._lock:
            if self._model is not None:
                return self._model
            if self._failed:
                return None
            try:
                from fastembed import TextEmbedding

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                logger.info(
                    "Auto-Topics: loading local CPU ONNX embedding model %s (cached in %s)",
                    self.model_name,
                    self.cache_dir,
                )
                self._model = TextEmbedding(
                    model_name=self.model_name,
                    cache_dir=str(self.cache_dir),
                )
                return self._model
            except Exception as exc:
                self._failed = True
                self._fail_reason = str(exc)
                logger.warning(
                    "Auto-Topics: local ONNX embedder unavailable (%s); falling back to LLM routing.",
                    exc,
                )
                return None

    def embed(self, text: str) -> Optional[list[float]]:
        clean = (text or "").strip()
        if not clean:
            return None
        model = self._ensure_loaded()
        if model is None:
            return None
        try:
            vec = next(model.embed([clean[:2000]]))
            return [float(x) for x in vec]
        except Exception as exc:
            logger.warning("Auto-Topics: embedding call failed: %s", exc)
            return None
