import asyncio
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.models import JobRequest, SceneItem


@dataclass
class SceneMedia:
    scene_number: int
    kind: Literal["video", "photo"]
    file_path: Path


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        try:
            data = json.loads(resp.text or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _fallback_asset(job: JobRequest, config: AppConfig, scene_number: int = 0) -> SceneMedia:
    if job.format == "long":
        p = config.root_dir / "assets" / "fallbacks" / "fallback_16x9.png"
    else:
        p = config.root_dir / "assets" / "fallbacks" / "fallback_9x16.png"
    return SceneMedia(scene_number=scene_number, kind="photo", file_path=p)


def _query_variants(query: str, topic: str) -> list[str]:
    q = re.sub(r"\s+", " ", (query or "").strip())
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", q) if len(w) > 2]
    out: list[str] = []
    for cand in [q, " ".join(words[:2]), words[0] if words else "", (topic or "").strip(), "space"]:
        c = cand.strip()
        if c and c.lower() not in {x.lower() for x in out}:
            out.append(c)
    return out


async def _search_unsplash(
    client: httpx.AsyncClient,
    access_key: str,
    query: str,
    orientation: str,
    limit: int = 3,
) -> list[dict[str, str]]:
    key = (access_key or "").strip()
    if not key or not query.strip():
        return []
    for use_orient in ([orientation, None] if orientation in {"portrait", "landscape"} else [None]):
        params: dict[str, str | int] = {"query": query, "per_page": limit}
        if use_orient:
            params["orientation"] = use_orient
        resp = await client.get(
            "https://api.unsplash.com/search/photos",
            params=params,
            headers={"Authorization": f"Client-ID {key}", "Accept-Version": "v1"},
        )
        if resp.status_code != 200:
            continue
        out: list[dict[str, str]] = []
        for p in _safe_json(resp).get("results") or []:
            urls = (p or {}).get("urls") or {}
            u = urls.get("regular") or urls.get("small") or urls.get("full")
            if u:
                out.append({"source": "unsplash", "url": str(u), "mime": "image/jpeg"})
        if out:
            return out
    return []


def _pollinations_candidates(query: str, job: JobRequest, seed: int) -> list[dict[str, str]]:
    if job.format == "long":
        w, h = 1280, 720
    else:
        w, h = 720, 1280
    u1 = f"https://image.pollinations.ai/prompt/{quote(query)}?width={w}&height={h}&seed={seed}&nologo=true"
    u2 = f"https://image.pollinations.ai/prompt/{quote(query)}?nologo=true"
    return [
        {"source": "pollinations", "url": u1, "mime": "image/jpeg"},
        {"source": "pollinations", "url": u2, "mime": "image/jpeg"},
    ]


async def _download_first_valid_image(
    client: httpx.AsyncClient,
    candidates: list[dict[str, str]],
    dest_base: Path,
) -> Path | None:
    seen: set[str] = set()
    for cand in candidates:
        url = (cand.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        mime = (cand.get("mime") or "").lower()
        ext = ".png" if "png" in mime else (".webp" if "webp" in mime else ".jpg")
        out_path = dest_base.with_suffix(ext)
        try:
            resp = await client.get(url, headers={"User-Agent": "yt-insta-bot/1.0"})
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ctype or "text/plain" in ctype or len(resp.content) < 4096:
                continue
            out_path.write_bytes(resp.content)
            return out_path
        except Exception:
            continue
    return None


async def fetch_scene_media(
    job: JobRequest,
    scenes: list[SceneItem],
    config: AppConfig,
    work_dir: Path,
) -> list[SceneMedia]:
    try:
        media_dir = work_dir / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        orientation = "landscape" if job.format == "long" else "portrait"
        unsplash_key = (
            (config.env.get("UNSPLASH_ACCESS_KEY") or "").strip()
            or (os.environ.get("UNSPLASH_ACCESS_KEY") or "").strip()
        )

        results: list[SceneMedia] = []
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            for idx, scene in enumerate(scenes, start=1):
                scene_num = getattr(scene, "scene_number", idx) or idx
                raw_query = (
                    getattr(scene, "visual_query", None)
                    or getattr(scene, "image_prompt", None)
                    or getattr(scene, "narration", None)
                    or job.topic
                )
                variants = _query_variants(str(raw_query), job.topic)

                candidates: list[dict[str, str]] = []
                if unsplash_key:
                    for v in variants:
                        try:
                            found = await _search_unsplash(client, unsplash_key, v, orientation, limit=3)
                            candidates.extend(found)
                        except Exception:
                            pass
                        if len(candidates) >= 3:
                            break
                if not candidates:
                    candidates.extend(_pollinations_candidates(variants[0], job, seed=scene_num * 101))

                saved_path = await _download_first_valid_image(
                    client,
                    candidates,
                    media_dir / f"scene_{scene_num:02d}",
                )
                if saved_path and saved_path.exists():
                    results.append(SceneMedia(scene_number=scene_num, kind="photo", file_path=saved_path))
                else:
                    results.append(_fallback_asset(job, config, scene_number=scene_num))

        if not results:
            results.append(_fallback_asset(job, config, scene_number=1))
        return results
    except Exception as exc:
        raise StageError("media_fetch", f"Scene media fetch failed: {exc}", cause=exc) from exc
