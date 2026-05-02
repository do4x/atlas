"""
02_analyze.py — Phase 2: Transcribe candidates, score relevance via Claude, build curriculum.

Three sub-phases:
  ① TRANSCRIBE — youtube-transcript-api (free, no API key). RO preferred, EN fallback.
  ② SCORE — Claude analizează transcript + title vs ALL topics, returnează matrice de scoruri.
            Detectează automat când un video acoperă multiple topicuri (cazul Denis: integrale).
  ③ CURATE — algoritm de selecție: pentru fiecare topic, alege best video. Grupează lecții
            când același video e best pentru >1 topic.

Cache pe disk pentru transcripts ȘI scoring (idempotent, cheap re-runs).

Usage:
    export ANTHROPIC_API_KEY="..."
    python 02_analyze.py --candidates cache/candidates.json --topics topics.json \\
        --output output/curriculum.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("analyze")


# ─────────────────────────────────────────────────────────────────────────────
# PHASE ① — Transcription
# ─────────────────────────────────────────────────────────────────────────────

class Transcriber:
    """Fetch YouTube transcripts using youtube-transcript-api (free, no auth)."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def get(self, video_id: str, prefer_lang: tuple[str, ...] = ("ro", "en")) -> dict | None:
        """
        Returns dict with {language, source: 'manual'|'auto', text, segments}
        or None if no transcript available.

        Cache miss is recorded as {} so we don't re-attempt.
        """
        cache_file = self.cache_dir / f"{video_id}.json"
        if cache_file.exists():
            data = json.loads(cache_file.read_text())
            return data if data else None  # {} = known unavailable

        result = self._fetch(video_id, prefer_lang)
        cache_file.write_text(json.dumps(result or {}, ensure_ascii=False, indent=2))
        return result

    def _fetch(self, video_id: str, prefer_lang: tuple[str, ...]) -> dict | None:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            from youtube_transcript_api._errors import (
                NoTranscriptFound, TranscriptsDisabled, VideoUnavailable
            )
        except ImportError:
            log.error("Install: pip install youtube-transcript-api")
            sys.exit(1)

        try:
            transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)
        except (TranscriptsDisabled, VideoUnavailable, Exception) as e:
            log.warning(f"  no transcripts for {video_id}: {type(e).__name__}")
            return None

        # Try in priority order: manual > auto, preferred lang first
        attempts = [
            ("manual", lambda: transcript_list.find_manually_created_transcript(prefer_lang)),
            ("auto", lambda: transcript_list.find_generated_transcript(prefer_lang)),
        ]
        for source, get_t in attempts:
            try:
                t = get_t()
                segments = t.fetch()
                text = " ".join(seg["text"] for seg in segments)
                return {
                    "language": t.language_code,
                    "source": source,
                    "text": text,
                    "segments_count": len(segments),
                    "duration_covered": segments[-1]["start"] + segments[-1]["duration"]
                                          if segments else 0,
                }
            except (NoTranscriptFound, Exception):
                continue
        return None


# ─────────────────────────────────────────────────────────────────────────────
# PHASE ② — LLM Relevance Scoring
# ─────────────────────────────────────────────────────────────────────────────

SCORING_PROMPT = """You are evaluating a YouTube video for inclusion in a high-school curriculum.

The transcript may be in Romanian or English. Match topics SEMANTICALLY regardless of language —
e.g. "limite de șiruri" ≡ "limits of sequences", "matrici" ≡ "matrices".

CURRICULUM TOPICS (ID — title):
{topics_block}

VIDEO METADATA:
- Title: {title}
- Channel: {channel}
- Duration: {duration_min} minutes
- Description: {description}

TRANSCRIPT (truncated if long):
---
{transcript}
---

TASK: Score each topic from 0-10:
  0    = topic not present
  1-3  = mentioned briefly, not actually taught
  4-6  = partially covered, useful as supplement
  7-8  = WELL covered, can serve as primary resource
  9-10 = COMPREHENSIVELY covered, definitive video

CRITICAL: A video CAN score high (≥7) on MULTIPLE topics if it genuinely teaches them all in depth.
Example: a 40-min video on "Integrale" might cover BOTH "Integrala definită" AND "Integrarea
funcțiilor raționale" — both should score ≥7.

Be strict: only give ≥7 if the topic is actually TAUGHT (definitions, examples, methods explained),
not just mentioned. Be honest about videos that don't fit any topic.

Respond with ONLY this JSON (no markdown fences, no preamble):
{{
  "scores": {{
    "<topic_id>": {{"score": <0-10>, "evidence": "<short quote/phrase from transcript>"}},
    ...
  }},
  "primary_topics": [<topic_ids with score ≥ 7>],
  "supplementary_topics": [<topic_ids with 4 ≤ score < 7>],
  "covers_multiple_topics": <bool>,
  "video_summary_one_sentence": "<what this video actually teaches>",
  "confidence": <0.0-1.0, lower if transcript is poor/missing>
}}

Include every topic ID in `scores`, even those with score 0 — this lets the curator skip them cleanly."""


class RelevanceScorer:
    """Use Claude to score video relevance for each topic."""

    def __init__(self, api_key: str, model: str, cache_dir: Path):
        try:
            from anthropic import Anthropic
        except ImportError:
            log.error("Install: pip install anthropic")
            sys.exit(1)
        self.client = Anthropic(api_key=api_key)
        self.model = model
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.api_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def score(self, candidate: dict, transcript: dict | None, topics: list[dict]) -> dict:
        cache_file = self.cache_dir / f"{candidate['video_id']}.json"
        if cache_file.exists():
            return json.loads(cache_file.read_text())

        # Filter topics to candidate's subject domain (math vs informatics)
        # to keep prompt short and scoring focused.
        domain_topics = topics  # let LLM see all; cross-domain matches near-impossible

        topics_block = "\n".join(
            f"  {t['id']} — {t['title']} (clasa {t['class']}, {t['subject']})"
            for t in domain_topics
        )

        transcript_text = (transcript or {}).get("text", "")
        if not transcript_text:
            transcript_text = "[NO TRANSCRIPT AVAILABLE — score based on title/description only, mark confidence ≤ 0.4]"
        elif len(transcript_text) > 40000:
            # Keep beginning + middle + end — preserves topic coverage signal
            third = 13000
            transcript_text = (
                transcript_text[:third] + "\n\n[...middle truncated...]\n\n" +
                transcript_text[len(transcript_text)//2 - third//2 : len(transcript_text)//2 + third//2] +
                "\n\n[...end portion...]\n\n" + transcript_text[-third:]
            )

        prompt = SCORING_PROMPT.format(
            topics_block=topics_block,
            title=candidate["title"],
            channel=candidate["channel_name"],
            duration_min=round(candidate.get("duration_seconds", 0) / 60, 1),
            description=(candidate.get("description") or "")[:500],
            transcript=transcript_text,
        )

        log.info(f"  scoring {candidate['video_id']} ({candidate['title'][:60]})")
        for attempt in range(3):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=4000,
                    messages=[{"role": "user", "content": prompt}],
                )
                self.api_calls += 1
                self.input_tokens += response.usage.input_tokens
                self.output_tokens += response.usage.output_tokens
                break
            except Exception as e:
                log.warning(f"  attempt {attempt+1} failed: {e}; retrying…")
                time.sleep(2 ** attempt)
        else:
            log.error(f"  scoring failed after 3 attempts: {candidate['video_id']}")
            return {"scores": {}, "primary_topics": [], "error": "scoring_failed"}

        text = response.content[0].text.strip()
        # Strip code fences if present
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.rsplit("```", 1)[0]
        try:
            result = json.loads(text)
        except json.JSONDecodeError as e:
            log.error(f"  JSON parse failed for {candidate['video_id']}: {e}")
            log.error(f"  raw response: {text[:500]}")
            return {"scores": {}, "primary_topics": [], "error": "parse_failed"}

        cache_file.write_text(json.dumps(result, indent=2, ensure_ascii=False))
        return result


# ─────────────────────────────────────────────────────────────────────────────
# PHASE ③ — Curator: optimal video → lesson assignment
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Lesson:
    """A lesson groups one video with the topic(s) it covers."""
    id: str
    video: dict
    topics_covered: list[dict]  # [{id, title, score, evidence}, ...]
    summary: str
    confidence: float

    @property
    def primary_topic_id(self) -> str:
        if not self.topics_covered:
            return ""
        return max(self.topics_covered, key=lambda t: t["score"])["id"]


def curate(candidates: list[dict], scorings: dict[str, dict], topics: list[dict],
           min_primary_score: int = 7, min_supplementary_score: int = 5) -> dict:
    """
    Build optimal curriculum.

    Strategy:
      1. For each topic, find the BEST candidate (highest score in `scores[topic_id]`).
      2. If a video is best for multiple topics, those topics share ONE lesson.
      3. For topics with no high-quality match (score < min_primary_score), record
         as `weakly_covered` with the best fallback (if any).
      4. Topics with no match at all → `uncovered`.
    """
    topic_index = {t["id"]: t for t in topics}
    candidate_index = {c["video_id"]: c for c in candidates}

    # Build flat list: (topic_id, video_id, score, evidence)
    scored_pairs = []
    for vid, scoring in scorings.items():
        for topic_id, info in (scoring.get("scores") or {}).items():
            if topic_id not in topic_index:
                continue
            scored_pairs.append({
                "topic_id": topic_id,
                "video_id": vid,
                "score": info.get("score", 0),
                "evidence": info.get("evidence", ""),
            })

    # Group by topic, pick best video per topic
    best_per_topic: dict[str, dict] = {}  # topic_id → best pair
    for pair in scored_pairs:
        cur = best_per_topic.get(pair["topic_id"])
        if cur is None or pair["score"] > cur["score"]:
            best_per_topic[pair["topic_id"]] = pair

    # Group topics by chosen video → multi-topic lessons
    video_to_topics: dict[str, list[dict]] = {}
    weakly_covered = []
    uncovered = []

    for topic in topics:
        best = best_per_topic.get(topic["id"])
        if best is None or best["score"] < min_supplementary_score:
            uncovered.append({"topic_id": topic["id"], "title": topic["title"],
                              "class": topic["class"], "subject": topic["subject"],
                              "best_score_seen": best["score"] if best else 0})
            continue
        if best["score"] < min_primary_score:
            # Weak — record but DON'T bundle into a lesson (avoids polluting
            # multi-topic lessons with marginal matches)
            weakly_covered.append({
                "topic_id": topic["id"],
                "title": topic["title"],
                "best_video_id": best["video_id"],
                "best_video_url": candidate_index.get(best["video_id"], {}).get("url", ""),
                "best_score": best["score"],
                "evidence": best["evidence"],
            })
            continue
        # Score ≥ min_primary_score → bundle into the chosen video's lesson
        video_to_topics.setdefault(best["video_id"], []).append({
            "topic_id": topic["id"],
            "title": topic["title"],
            "class": topic["class"],
            "subject": topic["subject"],
            "score": best["score"],
            "evidence": best["evidence"],
        })

    # Build lesson list
    lessons: list[dict] = []
    for i, (vid, topics_covered) in enumerate(video_to_topics.items(), 1):
        candidate = candidate_index.get(vid, {})
        scoring = scorings.get(vid, {})
        topics_covered.sort(key=lambda t: -t["score"])
        avg_score = sum(t["score"] for t in topics_covered) / len(topics_covered)
        lessons.append({
            "id": f"lesson_{i:03d}",
            "video": {
                "video_id": vid,
                "url": candidate.get("url", f"https://www.youtube.com/watch?v={vid}"),
                "title": candidate.get("title", ""),
                "channel": candidate.get("channel_name", ""),
                "duration_seconds": candidate.get("duration_seconds", 0),
                "thumbnail_url": candidate.get("thumbnail_url", ""),
                "view_count": candidate.get("view_count", 0),
            },
            "topics_covered": topics_covered,
            "covers_multiple": len(topics_covered) > 1,
            "summary": scoring.get("video_summary_one_sentence", ""),
            "confidence": scoring.get("confidence", 0.5),
            "average_score": round(avg_score, 2),
        })

    # Sort lessons: by class, then by primary topic ID
    def sort_key(lesson):
        first = lesson["topics_covered"][0]
        return (first["subject"], first["class"], first["topic_id"])
    lessons.sort(key=sort_key)
    # Re-number after sort
    for i, lesson in enumerate(lessons, 1):
        lesson["id"] = f"lesson_{i:03d}"

    return {
        "lessons": lessons,
        "weakly_covered": weakly_covered,
        "uncovered": uncovered,
        "stats": {
            "lessons_total": len(lessons),
            "topics_total": len(topics),
            "topics_well_covered": len(topics) - len(weakly_covered) - len(uncovered),
            "topics_weakly_covered": len(weakly_covered),
            "topics_uncovered": len(uncovered),
            "multi_topic_lessons": sum(1 for l in lessons if l["covers_multiple"]),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Main pipeline
# ─────────────────────────────────────────────────────────────────────────────

def analyze(candidates_path: Path, topics_path: Path, output_path: Path,
            model: str, max_videos: int | None) -> None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        log.error("Missing ANTHROPIC_API_KEY env var.")
        sys.exit(1)

    topics = json.loads(topics_path.read_text())["topics"]
    candidates_data = json.loads(candidates_path.read_text())
    candidates = candidates_data["candidates"]
    if max_videos:
        candidates = candidates[:max_videos]

    log.info(f"Loaded {len(candidates)} candidates, {len(topics)} topics")

    transcriber = Transcriber(Path("cache/transcripts"))
    scorer = RelevanceScorer(api_key, model, Path("cache/scoring"))

    transcripts: dict[str, dict | None] = {}
    scorings: dict[str, dict] = {}

    log.info("─── PHASE ① TRANSCRIBE ───")
    for i, c in enumerate(candidates, 1):
        log.info(f"[{i:>3}/{len(candidates)}] transcript: {c['video_id']} ({c['title'][:60]})")
        transcripts[c["video_id"]] = transcriber.get(c["video_id"])
    n_with = sum(1 for t in transcripts.values() if t)
    log.info(f"✓ Got {n_with}/{len(candidates)} transcripts")

    log.info("─── PHASE ② SCORE ───")
    for i, c in enumerate(candidates, 1):
        log.info(f"[{i:>3}/{len(candidates)}] score:      {c['video_id']}")
        scorings[c["video_id"]] = scorer.score(c, transcripts[c["video_id"]], topics)
    log.info(f"✓ Scored {len(scorings)} videos | "
             f"API calls: {scorer.api_calls} | "
             f"tokens: {scorer.input_tokens} in / {scorer.output_tokens} out")

    log.info("─── PHASE ③ CURATE ───")
    curriculum = curate(candidates, scorings, topics)

    output = {
        "_meta": {
            "topics_total": len(topics),
            "candidates_analyzed": len(candidates),
            "transcripts_available": n_with,
            "model": model,
        },
        **curriculum,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(output, indent=2, ensure_ascii=False))

    s = curriculum["stats"]
    log.info(f"✓ Curriculum written → {output_path}")
    log.info(f"  Lessons: {s['lessons_total']} (multi-topic: {s['multi_topic_lessons']})")
    log.info(f"  Topics:  {s['topics_well_covered']} well covered / "
             f"{s['topics_weakly_covered']} weakly / {s['topics_uncovered']} uncovered")


def main():
    parser = argparse.ArgumentParser(description="Transcribe + score + curate.")
    parser.add_argument("--candidates", type=Path, default=Path("cache/candidates.json"))
    parser.add_argument("--topics", type=Path, default=Path("topics.json"))
    parser.add_argument("--output", type=Path, default=Path("output/curriculum.json"))
    parser.add_argument("--model", default="claude-sonnet-4-5",
                        help="Claude model for scoring (sonnet recommended for quality)")
    parser.add_argument("--max-videos", type=int, default=None,
                        help="Limit for quick testing")
    args = parser.parse_args()

    analyze(args.candidates, args.topics, args.output, args.model, args.max_videos)


if __name__ == "__main__":
    main()
