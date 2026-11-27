"""
src/pipeline/reranker.py — Gemini-powered LLM reranker.

Sends each retrieved chunk to gemini-3.7-flash and asks it to score
relevance on a 0–10 scale relative to the incident query. Chunks below
RERANKER_THRESHOLD are filtered out. Survivors are sorted descending by score.
"""
import json
import time
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from google import genai
from google.genai import types
from config import RERANKER_FALLBACK_MODELS, RERANKER_THRESHOLD, TOP_K_FINAL
from src.pipeline.llm_fallback import generate_with_fallback


_BATCH_SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {
                        "type": "integer",
                        "description": "0-based index of the candidate chunk in this batch",
                    },
                    "score": {
                        "type": "number",
                        "description": "Relevance score from 0 (irrelevant) to 10 (critical evidence)",
                    },
                    "reason": {
                        "type": "string",
                        "description": "One-sentence explanation for the score",
                    },
                },
                "required": ["index", "score", "reason"],
            },
        }
    },
    "required": ["scores"],
}

_SYSTEM_PROMPT = (
    "You are an expert SRE triaging a production incident. "
    "Score the relevance of each provided document chunk to the incident query. "
    "A score of 10 means the chunk is direct evidence (e.g. exact error log, root-cause commit, active alert). "
    "A score of 0 means completely unrelated. "
    "Return ONLY valid JSON matching the schema with one entry per chunk index."
)


class Reranker:
    """
    LLM-based reranker using gemini-3.7-flash.

    Scores candidates in batches (to avoid per-chunk rate limits and latency),
    filters chunks below RERANKER_THRESHOLD, and returns top TOP_K_FINAL
    chunks sorted by score descending.
    """

    def __init__(
        self,
        client: genai.Client,
        inter_call_delay: float = 0.1,
        batch_size: int = 15,
    ):
        self.client = client
        self.delay = inter_call_delay
        self.batch_size = batch_size

    def rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """Score all candidates in batches and return the highest-scoring ones."""
        if not candidates:
            return []

        scored: list[dict] = []
        for start in range(0, len(candidates), self.batch_size):
            batch = candidates[start : start + self.batch_size]
            batch_scores = self._score_batch(query, batch)
            for idx, candidate in enumerate(batch):
                score, reason = batch_scores.get(idx, (0.0, "not scored"))
                if score >= RERANKER_THRESHOLD:
                    scored.append(
                        {
                            **candidate,
                            "reranker_score": score,
                            "reranker_reason": reason,
                        }
                    )
            if self.delay > 0 and start + self.batch_size < len(candidates):
                time.sleep(self.delay)

        scored.sort(key=lambda x: x["reranker_score"], reverse=True)
        return scored[:TOP_K_FINAL]

    def _score_batch(
        self, query: str, batch: list[dict]
    ) -> dict[int, tuple[float, str]]:
        """Score a batch of candidates in a single Gemini call."""
        chunks_block: list[str] = []
        for idx, candidate in enumerate(batch):
            meta = candidate.get("metadata", {})
            source = meta.get("source", "unknown").upper()
            doc_id = meta.get("doc_id", "")
            text = candidate["text"][:1000]
            chunks_block.append(
                f"### Chunk [{idx}]\nSource: {source} | ID: {doc_id}\n{text}"
            )

        user_prompt = (
            f"## Incident Query\n{query}\n\n"
            f"## Document Chunks ({len(batch)} total)\n\n"
            + "\n\n".join(chunks_block)
        )

        try:
            raw_text, used_model = generate_with_fallback(
                client=self.client,
                models=RERANKER_FALLBACK_MODELS,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=_BATCH_SCORE_SCHEMA,
                ),
                label="reranker",
            )
            data = json.loads(raw_text)
            results: dict[int, tuple[float, str]] = {}
            for item in data.get("scores", []):
                idx = int(item["index"])
                results[idx] = (float(item.get("score", 0.0)), str(item.get("reason", "")))
            return results
        except Exception as e:
            print(f"[reranker] batch scoring error: {e}", flush=True)
            # Fall back to vector similarity so investigation still completes
            fallback: dict[int, tuple[float, str]] = {}
            for idx, candidate in enumerate(batch):
                dist = float(candidate.get("distance", 0.5))
                sim_score = max(RERANKER_THRESHOLD, min(10.0, (1.0 - dist) * 10.0))
                fallback[idx] = (sim_score, f"vector-similarity fallback ({e})")
            return fallback

