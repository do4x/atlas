"""
01_discover.py — Phase 1: Discover candidate YouTube videos for each topic.

Pentru fiecare topic, caută pe canalele relevante folosind YouTube Data API v3.
Returnează top N candidați per (topic × canal), cu metadata completă.

Cache pe disk (JSON), idempotent: re-run = no extra API calls.

Usage:
    export YOUTUBE_API_KEY="..."
    python 01_discover.py --topics topics.json --output cache/candidates.json
    python 01_discover.py --topics topics.json --max-per-channel 5 --force-refresh

Cost: ~100 search units per query × ~70 topics × 2-3 channels = ~21K units.
YouTube free tier = 10K units/day → run în 2 zile sau cere quota increase.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("discover")


# ─────────────────────────────────────────────────────────────────────────────
# Data models
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class VideoCandidate:
    """A candidate video found via search."""
    video_id: str
    title: str
    description: str
    channel_id: str
    channel_name: str
    published_at: str
    thumbnail_url: str
    url: str
    duration_seconds: int = 0  # filled by enrich_with_details
    view_count: int = 0
    discovered_for_topic: str = ""
    discovered_via_query: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Channel mapping: topic.subject + channel.subjects → which channels to query
# ─────────────────────────────────────────────────────────────────────────────

def channels_for_topic(topic: dict, channels: dict) -> list[tuple[str, dict]]:
    """Return (channel_key, channel_meta) for channels whose subject matches the topic."""
    matches = []
    for key, meta in channels.items():
        if topic["subject"] in meta["subjects"]:
            matches.append((key, meta))
    return matches


def queries_for_topic_channel(topic: dict, channel_meta: dict) -> list[str]:
    """Pick the right query list (RO or EN) based on channel language."""
    lang = channel_meta["language"]
    field_name = f"queries_{lang}"
    return topic.get(field_name) or topic.get("queries_ro") or [topic["title"]]


# ─────────────────────────────────────────────────────────────────────────────
# Cache utilities
# ─────────────────────────────────────────────────────────────────────────────

def cache_key(channel_id: str, query: str) -> str:
    h = hashlib.md5(f"{channel_id}::{query}".encode()).hexdigest()[:12]
    return h


def load_cache(cache_dir: Path, key: str) -> list | None:
    f = cache_dir / f"{key}.json"
    if f.exists():
        try:
            return json.loads(f.read_text())
        except Exception:
            return None
    return None


def save_cache(cache_dir: Path, key: str, data: list) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"{key}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))


# ─────────────────────────────────────────────────────────────────────────────
# YouTube API client
# ─────────────────────────────────────────────────────────────────────────────

class YouTubeSearcher:
    def __init__(self, api_key: str, cache_dir: Path):
        self.youtube = build("youtube", "v3", developerKey=api_key, cache_discovery=False)
        self.cache_dir = cache_dir
        self.api_calls_made = 0

    def search(self, channel_id: str, query: str, max_results: int = 5,
               force_refresh: bool = False) -> list[dict]:
        """Search a specific channel. Cached unless force_refresh."""
        key = cache_key(channel_id, query)
        if not force_refresh:
            cached = load_cache(self.cache_dir, key)
            if cached is not None:
                log.debug(f"  cache hit: {channel_id[:6]}… query='{query[:40]}'")
                return cached

        log.info(f"  → API: channel={channel_id[:6]}… query='{query[:60]}'")
        try:
            response = self.youtube.search().list(
                part="snippet",
                channelId=channel_id,
                q=query,
                type="video",
                maxResults=max_results,
                order="relevance",
            ).execute()
            self.api_calls_made += 1
        except HttpError as e:
            log.error(f"  API error for query='{query}': {e}")
            return []

        items = response.get("items", [])
        save_cache(self.cache_dir, key, items)
        return items

    def enrich_with_details(self, video_ids: list[str]) -> dict[str, dict]:
        """Fetch duration + view count for a batch of video IDs (50 max per call)."""
        details = {}
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            cache_keys = [f"detail_{vid}" for vid in batch]
            uncached = [vid for vid, k in zip(batch, cache_keys)
                        if not (self.cache_dir / f"{k}.json").exists()]

            # Load cached details
            for vid, k in zip(batch, cache_keys):
                cached = load_cache(self.cache_dir, k)
                if cached:
                    details[vid] = cached

            if not uncached:
                continue

            log.info(f"  → API: video details for {len(uncached)} videos")
            try:
                response = self.youtube.videos().list(
                    part="contentDetails,statistics",
                    id=",".join(uncached),
                ).execute()
                self.api_calls_made += 1
            except HttpError as e:
                log.error(f"  API error fetching details: {e}")
                continue

            for item in response.get("items", []):
                vid = item["id"]
                duration_iso = item.get("contentDetails", {}).get("duration", "PT0S")
                d = {
                    "duration_seconds": parse_iso_duration(duration_iso),
                    "view_count": int(item.get("statistics", {}).get("viewCount", 0)),
                }
                details[vid] = d
                save_cache(self.cache_dir, f"detail_{vid}", d)
        return details


def parse_iso_duration(s: str) -> int:
    """Parse PT1H23M45S → 5025 seconds. Minimal parser."""
    import re
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s)
    if not m:
        return 0
    h, mi, se = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + se


# ─────────────────────────────────────────────────────────────────────────────
# Main pipeline
# ─────────────────────────────────────────────────────────────────────────────

def discover(topics_path: Path, output_path: Path, max_per_channel: int,
             force_refresh: bool) -> None:
    api_key = os.environ.get("YOUTUBE_API_KEY")
    if not api_key:
        log.error("Missing YOUTUBE_API_KEY env var.")
        log.error("Get one at: https://console.cloud.google.com/apis/credentials")
        sys.exit(1)

    data = json.loads(topics_path.read_text())
    channels = data["channels"]
    topics = data["topics"]

    log.info(f"Loaded {len(topics)} topics, {len(channels)} channels")

    cache_dir = Path("cache/discover")
    searcher = YouTubeSearcher(api_key, cache_dir)

    # Stage 1: search per (topic, channel)
    all_candidates: list[VideoCandidate] = []
    seen_video_ids: set[str] = set()

    for i, topic in enumerate(topics, 1):
        log.info(f"[{i:>3}/{len(topics)}] {topic['id']} — {topic['title']}")
        for channel_key, channel_meta in channels_for_topic(topic, channels):
            queries = queries_for_topic_channel(topic, channel_meta)
            for query in queries:
                items = searcher.search(channel_meta["id"], query, max_per_channel,
                                         force_refresh)
                for item in items:
                    vid = item["id"]["videoId"]
                    if vid in seen_video_ids:
                        # Dedup but record this topic also discovered it
                        for c in all_candidates:
                            if c.video_id == vid and c.discovered_for_topic != topic["id"]:
                                # No-op; handled by candidate-level multi-topic in next phase
                                pass
                        continue
                    seen_video_ids.add(vid)
                    snip = item["snippet"]
                    all_candidates.append(VideoCandidate(
                        video_id=vid,
                        title=snip["title"],
                        description=snip.get("description", ""),
                        channel_id=channel_meta["id"],
                        channel_name=channel_meta["name"],
                        published_at=snip.get("publishedAt", ""),
                        thumbnail_url=snip.get("thumbnails", {}).get("high", {}).get("url", ""),
                        url=f"https://www.youtube.com/watch?v={vid}",
                        discovered_for_topic=topic["id"],
                        discovered_via_query=query,
                    ))

    # Stage 2: enrich with duration + view count (batch)
    log.info(f"Enriching {len(all_candidates)} unique videos with details…")
    details = searcher.enrich_with_details([c.video_id for c in all_candidates])
    for c in all_candidates:
        d = details.get(c.video_id, {})
        c.duration_seconds = d.get("duration_seconds", 0)
        c.view_count = d.get("view_count", 0)

    # Stage 3: write output
    output = {
        "_meta": {
            "topics_total": len(topics),
            "channels_used": list(channels.keys()),
            "candidates_total": len(all_candidates),
            "api_calls_made_this_run": searcher.api_calls_made,
        },
        "candidates": [asdict(c) for c in all_candidates],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(output, indent=2, ensure_ascii=False))
    log.info(f"✓ Wrote {len(all_candidates)} candidates → {output_path}")
    log.info(f"  API calls this run: {searcher.api_calls_made}")


def main():
    parser = argparse.ArgumentParser(description="Discover YouTube videos for curriculum topics.")
    parser.add_argument("--topics", type=Path, default=Path("topics.json"))
    parser.add_argument("--output", type=Path, default=Path("cache/candidates.json"))
    parser.add_argument("--max-per-channel", type=int, default=5,
                        help="Max video candidates per (topic, query) pair")
    parser.add_argument("--force-refresh", action="store_true",
                        help="Bypass cache and re-query the API")
    args = parser.parse_args()

    discover(args.topics, args.output, args.max_per_channel, args.force_refresh)


if __name__ == "__main__":
    main()
