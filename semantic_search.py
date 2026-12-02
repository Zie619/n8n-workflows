#!/usr/bin/env python3
"""
Offline CPU Semantic Search Engine for n8n Workflows.

Uses a lightweight quantized ONNX embedding model (BAAI/bge-small-en-v1.5)
via fastembed (~200-350 MB RAM on CPU, ~1.5 MB cached vector index) to match
natural-language user descriptions to the most relevant workflows.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import numpy as np
    from fastembed import TextEmbedding

    AI_DEPENDENCIES_AVAILABLE = True
except ImportError:
    np = None  # type: ignore
    TextEmbedding = None  # type: ignore
    AI_DEPENDENCIES_AVAILABLE = False

from workflow_db import WorkflowDatabase

DEFAULT_MODEL_NAME = "BAAI/bge-small-en-v1.5"
DEFAULT_INDEX_PATH = "database/workflow_embeddings.npz"
DEFAULT_MODEL_CACHE_DIR = "database/models"
INDEX_SCHEMA_VERSION = 2

_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for",
    "from", "get", "how", "i", "if", "in", "into", "is", "it", "make", "me",
    "my", "of", "on", "or", "our", "so", "that", "the", "their", "them",
    "then", "this", "to", "use", "using", "want", "we", "what", "when",
    "where", "which", "who", "will", "with", "would", "you", "your",
}
_GENERIC_NODES = {"stickynote", "noop", "stopanderror"}


class SemanticSearchEngine:
    """Offline CPU vector + hybrid search over indexed n8n workflows."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL_NAME,
        index_path: str = DEFAULT_INDEX_PATH,
        cache_dir: str = DEFAULT_MODEL_CACHE_DIR,
    ) -> None:
        self.model_name = model_name
        self.index_path = Path(index_path)
        self.cache_dir = Path(cache_dir)
        self._model: Optional[Any] = None
        self._embeddings: Optional[Any] = None  # float32 normalized (N, D)
        self._filenames: List[str] = []
        self._workflow_count: int = 0
        self._last_error: Optional[str] = None

    @staticmethod
    def is_available() -> bool:
        """Return True if fastembed and numpy are installed."""
        return AI_DEPENDENCIES_AVAILABLE

    @property
    def is_ready(self) -> bool:
        """Return True if the embedding index is loaded in memory."""
        return self._embeddings is not None and len(self._filenames) > 0

    def get_status(self) -> Dict[str, Any]:
        """Return current status of the offline AI search engine."""
        return {
            "available": self.is_available(),
            "ready": self.is_ready,
            "model": self.model_name,
            "indexed_workflows": len(self._filenames),
            "index_exists": self.index_path.exists(),
            "error": self._last_error,
        }

    def _get_model(self) -> Any:
        """Lazy-load the CPU ONNX embedding model."""
        if not AI_DEPENDENCIES_AVAILABLE:
            raise RuntimeError(
                "Offline AI dependencies not installed. Run: pip install -r requirements-ai.txt"
            )
        if self._model is None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            # Limit ONNX Runtime threads so CPU usage stays responsive on low-spec machines
            threads = max(1, min(4, os.cpu_count() or 2))
            prev_offline = os.environ.get("HF_HUB_OFFLINE")
            try:
                # Prefer cached local model so offline queries never stall on HF Hub checks
                os.environ["HF_HUB_OFFLINE"] = "1"
                self._model = TextEmbedding(
                    model_name=self.model_name,
                    cache_dir=str(self.cache_dir),
                    threads=threads,
                    local_files_only=True,
                )
            except Exception:
                if prev_offline is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = prev_offline
                self._model = TextEmbedding(
                    model_name=self.model_name,
                    cache_dir=str(self.cache_dir),
                    threads=threads,
                )
        return self._model

    @staticmethod
    def _build_document_text(workflow: Dict[str, Any]) -> str:
        """Build a clean, signal-rich text representation of a workflow for embedding."""
        name = (workflow.get("name") or "").strip()
        raw_desc = (workflow.get("description") or "").strip()
        # Strip repetitive boilerplate so cosine similarity reflects actual domain meaning
        clean_desc = re.sub(
            r"This workflow integrates \d+ different services:.*?error handling and security\.",
            "",
            raw_desc,
            flags=re.IGNORECASE | re.DOTALL,
        ).strip()
        if clean_desc.lower().startswith("automated workflow:"):
            clean_desc = clean_desc[len("automated workflow:") :].strip()

        trigger = workflow.get("trigger_type") or ""
        integrations = [
            i for i in (workflow.get("integrations") or []) if i.lower() not in _GENERIC_NODES
        ]
        tags = workflow.get("tags") or []
        filename_clean = (
            (workflow.get("filename") or "")
            .replace(".json", "")
            .replace("_", " ")
        )
        # Remove leading numeric ID from filename (e.g. "0123 ")
        filename_clean = re.sub(r"^\d+\s+", "", filename_clean)

        parts = [name]
        if clean_desc and clean_desc.lower() != name.lower():
            parts.append(clean_desc)
        if integrations:
            parts.append("Services: " + ", ".join(integrations))
        if trigger:
            parts.append(f"Trigger: {trigger}")
        if tags:
            parts.append("Tags: " + ", ".join(tags))
        if filename_clean:
            parts.append(filename_clean)
        return ". ".join(p for p in parts if p)

    def ensure_index(self, db: WorkflowDatabase, force: bool = False) -> bool:
        """Load cached embeddings if current, or compute and save them."""
        if not AI_DEPENDENCIES_AVAILABLE:
            self._last_error = "fastembed/numpy not installed"
            return False

        try:
            stats = db.get_stats()
            total_in_db = int(stats.get("total", 0))
            if total_in_db == 0:
                self._last_error = "Workflow database is empty"
                return False

            if not force and self.index_path.exists():
                data = np.load(self.index_path, allow_pickle=False)
                cached_count = int(data["workflow_count"][0]) if "workflow_count" in data else 0
                cached_model = str(data["model_name"][0]) if "model_name" in data else ""
                cached_ver = int(data["schema_version"][0]) if "schema_version" in data else 1
                if (
                    cached_count == total_in_db
                    and cached_model == self.model_name
                    and cached_ver == INDEX_SCHEMA_VERSION
                ):
                    self._embeddings = data["embeddings"].astype(np.float32)
                    self._filenames = data["filenames"].tolist()
                    self._workflow_count = cached_count
                    self._last_error = None
                    return True

            # Build fresh embeddings
            start = time.time()
            workflows, _ = db.search_workflows(limit=max(10000, total_in_db + 100), offset=0)
            if not workflows:
                self._last_error = "No workflows found to embed"
                return False

            texts = [self._build_document_text(w) for w in workflows]
            filenames = [w["filename"] for w in workflows]

            model = self._get_model()
            vectors = list(model.embed(texts, batch_size=64))
            emb_matrix = np.asarray(vectors, dtype=np.float32)

            # L2-normalize so dot product == cosine similarity
            norms = np.linalg.norm(emb_matrix, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1.0, norms)
            emb_matrix = emb_matrix / norms

            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(
                self.index_path,
                embeddings=emb_matrix.astype(np.float16),
                filenames=np.asarray(filenames),
                workflow_count=np.asarray([total_in_db], dtype=np.int64),
                model_name=np.asarray([self.model_name]),
                schema_version=np.asarray([INDEX_SCHEMA_VERSION], dtype=np.int64),
            )

            self._embeddings = emb_matrix
            self._filenames = filenames
            self._workflow_count = total_in_db
            self._last_error = None
            elapsed = time.time() - start
            print(f"AI search index built for {len(filenames)} workflows in {elapsed:.1f}s")
            return True
        except Exception as exc:
            self._last_error = str(exc)
            print(f"Warning: Failed to initialize AI search index: {exc}")
            return False

    def search(
        self,
        query: str,
        db: WorkflowDatabase,
        trigger_filter: str = "all",
        complexity_filter: str = "all",
        active_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Perform hybrid semantic + keyword search and return (workflows, total)."""
        query_clean = (query or "").strip()
        if not query_clean:
            return db.search_workflows(
                query="",
                trigger_filter=trigger_filter,
                complexity_filter=complexity_filter,
                active_only=active_only,
                limit=limit,
                offset=offset,
            )

        if not self.is_ready and not self.ensure_index(db):
            return db.search_workflows(
                query=query_clean,
                trigger_filter=trigger_filter,
                complexity_filter=complexity_filter,
                active_only=active_only,
                limit=limit,
                offset=offset,
            )

        assert self._embeddings is not None
        model = self._get_model()
        q_vec = next(model.query_embed(query_clean))
        q_vec = np.asarray(q_vec, dtype=np.float32)
        q_norm = np.linalg.norm(q_vec)
        if q_norm > 0:
            q_vec = q_vec / q_norm

        # Cosine similarity across all workflows (< 1ms for ~2k workflows)
        scores = self._embeddings @ q_vec

        # Extract meaningful query tokens for keyword/integration boosting
        raw_tokens = re.findall(r"[a-z0-9]+", query_clean.lower())
        query_tokens = [t for t in raw_tokens if len(t) >= 3 and t not in _STOP_WORDS]
        # Simple domain synonyms so "mail" also boosts "email"/"gmail", etc.
        expanded_tokens = set(query_tokens)
        if "mail" in expanded_tokens:
            expanded_tokens.update({"email", "gmail", "sendgrid", "smtp", "imap"})
        if "website" in expanded_tokens or "web" in expanded_tokens:
            expanded_tokens.update({"webhook", "http", "form"})

        # Fetch all workflows matching metadata filters from SQLite in one query
        all_filtered, _ = db.search_workflows(
            query="",
            trigger_filter=trigger_filter,
            complexity_filter=complexity_filter,
            active_only=active_only,
            limit=max(10000, len(self._filenames) + 100),
            offset=0,
        )
        filtered_by_name = {w["filename"]: w for w in all_filtered}

        scored_results: List[Tuple[float, Dict[str, Any]]] = []
        for idx, fname in enumerate(self._filenames):
            wf = filtered_by_name.get(fname)
            if wf is None:
                continue
            sim = float(scores[idx])

            # Keyword overlap boost against workflow name, integrations, and filename
            token_boost = 0.0
            if expanded_tokens:
                haystack = " ".join(
                    [
                        (wf.get("name") or "").lower(),
                        " ".join(wf.get("integrations") or []).lower(),
                        fname.lower(),
                    ]
                )
                hits = sum(1 for tok in expanded_tokens if tok in haystack)
                if hits > 0:
                    token_boost = min(0.20, hits * 0.05)

            combined = sim + token_boost
            wf_copy = dict(wf)
            wf_copy["ai_score"] = round(max(0.0, min(1.0, sim)), 4)
            scored_results.append((combined, wf_copy))

        scored_results.sort(key=lambda item: item[0], reverse=True)

        # Keep only relevant matches instead of returning all 2,061 workflows
        if scored_results:
            top_score = scored_results[0][0]
            cutoff = max(0.45, top_score - 0.14)
            relevant = [item for item in scored_results if item[0] >= cutoff]
            if len(relevant) < 10:
                relevant = scored_results[:10]
            scored_results = relevant[:100]

        total = len(scored_results)
        page_items = [item[1] for item in scored_results[offset : offset + limit]]
        return page_items, total


def main() -> None:
    """CLI entrypoint to pre-build the offline semantic search index."""
    import argparse

    parser = argparse.ArgumentParser(description="Build offline AI workflow search index")
    parser.add_argument("--force", action="store_true", help="Rebuild embeddings even if cached")
    parser.add_argument("--db", default="database/workflows.db", help="Path to SQLite database")
    args = parser.parse_args()

    db = WorkflowDatabase(args.db)
    engine = SemanticSearchEngine()
    if not engine.is_available():
        print("Error: fastembed/numpy not installed. Install with: pip install -r requirements-ai.txt")
        raise SystemExit(1)

    ok = engine.ensure_index(db, force=args.force)
    if not ok:
        print(f"Failed to build AI index: {engine.get_status().get('error')}")
        raise SystemExit(1)

    status = engine.get_status()
    print(
        f"AI index ready: {status['indexed_workflows']} workflows embedded with {status['model']}"
    )


if __name__ == "__main__":
    main()
