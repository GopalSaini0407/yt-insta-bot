import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.config_loader import AppConfig, load_app_config
from app.db import StateDB
from app.error_handler import ErrorDetails, StageError, inspect_exception, log_error
from app.media_fetcher import fetch_scene_media
from app.models import JobRequest, PartClip, ScriptPayload
from app.notifier import notify_job_error, send_telegram_message, send_telegram_preview
from app.prompt_parser import parse_job_request
from app.publisher_ig import upload_part_to_instagram_private
from app.publisher_yt import upload_part_to_youtube_private
from app.script_gen import generate_script
from app.tts_engine import synthesize_voiceover
from app.video_editor import render_videos


def _pending_store_path(cfg: AppConfig) -> Path:
    env_path = (os.getenv("PENDING_REVIEWS_PATH") or "").strip()
    if env_path:
        p = Path(env_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    p = cfg.root_dir / "work" / "pending_reviews.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def load_pending_reviews(cfg: AppConfig) -> dict[str, dict[str, Any]]:
    path = _pending_store_path(cfg)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_pending_review(cfg: AppConfig, job_id: str, record: dict[str, Any]) -> None:
    store = load_pending_reviews(cfg)
    store[job_id] = record
    _pending_store_path(cfg).write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def pop_pending_review(cfg: AppConfig, job_id: str) -> dict[str, Any] | None:
    store = load_pending_reviews(cfg)
    record = store.pop(job_id, None)
    _pending_store_path(cfg).write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def _extract_raw_prompt(job: JobRequest, fallback: str = "") -> str:
    for attr in ("raw_prompt", "prompt", "raw_text", "text", "topic"):
        val = getattr(job, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def _resolve_ig_video_url(part: PartClip, project_root: Path) -> str | None:
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    mp4_env = (os.getenv("MP4_URL") or "").strip()

    if base_url and getattr(part, "file_path", None):
        fp = Path(part.file_path)
        if not fp.is_absolute():
            fp = (project_root / fp).resolve()
        else:
            fp = fp.resolve()
        try:
            rel = fp.relative_to(project_root.resolve()).as_posix()
            encoded_rel = "/".join(quote(seg) for seg in rel.split("/"))
            return f"{base_url}/{encoded_rel}"
        except ValueError:
            pass

    if mp4_env:
        return mp4_env
    return getattr(part, "youtube_url", None)


def _serialize_parts(parts: list[PartClip]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in parts:
        out.append(
            {
                "part_number": p.part_number,
                "label": p.label,
                "duration_sec": p.duration_sec,
                "file_path": str(p.file_path),
                "youtube_url": p.youtube_url,
                "instagram_url": p.instagram_url,
            }
        )
    return out


def _deserialize_parts(raw_parts: list[dict[str, Any]]) -> list[PartClip]:
    parts: list[PartClip] = []
    for item in raw_parts:
        parts.append(
            PartClip(
                part_number=int(item.get("part_number", 1)),
                label=str(item.get("label", "Full Video")),
                duration_sec=float(item.get("duration_sec", 0.0)),
                file_path=str(item.get("file_path", "")),
                youtube_url=item.get("youtube_url"),
                instagram_url=item.get("instagram_url"),
            )
        )
    return parts


async def _render_preview_assets(
    job: JobRequest,
    cfg: AppConfig,
    db: StateDB,
    work_dir: Path,
    attempt: int = 1,
    raw_prompt: str = "",
) -> tuple[ScriptPayload, list[PartClip]]:
    script = await asyncio.to_thread(generate_script, job, cfg)
    tts = await synthesize_voiceover(job, script, cfg, work_dir)
    media_items = await fetch_scene_media(job, script.scenes, cfg, work_dir)
    parts = await asyncio.to_thread(render_videos, job, script, tts, media_items, cfg, work_dir)

    record = {
        "job_id": job.job_id,
        "raw_prompt": _extract_raw_prompt(job, fallback=raw_prompt),
        "channel_id": job.channel_id,
        "topic": job.topic,
        "format": job.format,
        "mood": job.mood,
        "language": job.language,
        "voice_gender": job.voice_gender,
        "multispeaker": job.multispeaker,
        "attempt": attempt,
        "work_dir": str(work_dir),
        "script": script.model_dump() if hasattr(script, "model_dump") else script.dict(),
        "parts": _serialize_parts(parts),
    }
    save_pending_review(cfg, job.job_id, record)
    return script, parts


async def run_pipeline(
    raw_prompt: str,
    config: AppConfig | None = None,
    job_id: str | None = None,
    dry_run_publish: bool = False,
    cleanup_temp: bool = True,
    require_preview: bool = True,
    chat_id: int | str | None = None,
) -> list[PartClip]:
    cfg = config or load_app_config()
    db = StateDB(cfg.env["DATABASE_URL"])
    job: JobRequest | None = None
    work_dir: Path | None = None
    current_stage = "init"

    try:
        current_stage = "db_init"
        await db.init_schema()

        current_stage = "prompt_parse"
        job = parse_job_request(raw_prompt, cfg, job_id=job_id)
        work_dir = cfg.root_dir / "work" / job.job_id
        work_dir.mkdir(parents=True, exist_ok=True)

        current_stage = "db_create_job"
        is_new = await db.create_job(
            job_id=job.job_id,
            channel_id=job.channel_id,
            topic=job.topic,
            fmt=job.format,
            mood=job.mood,
            meta={"language": job.language, "multispeaker": job.multispeaker, "status": "preview_pending"},
        )
        if not is_new:
            raise StageError("db_create_job", f"Duplicate job_id '{job.job_id}' already in progress.")

        current_stage = "preview_render"
        script, parts = await _render_preview_assets(
            job,
            cfg,
            db,
            work_dir,
            attempt=1,
            raw_prompt=raw_prompt,
        )

        if require_preview and not dry_run_publish:
            current_stage = "send_preview"
            chat_targets = [str(chat_id)] if chat_id is not None else None
            await send_telegram_preview(job, script, parts, cfg, attempt=1, chat_ids=chat_targets)
            return parts

        return await publish_approved_job(
            job_id=job.job_id,
            config=cfg,
            dry_run_publish=dry_run_publish,
            cleanup_temp=cleanup_temp,
            chat_id=chat_id,
        )

    except Exception as exc:
        details: ErrorDetails = inspect_exception(
            exc,
            stage=current_stage,
            job_id=job.job_id if job else job_id,
            project_root=cfg.root_dir,
        )
        log_error(details)
        await notify_job_error(details, cfg)
        raise


async def publish_approved_job(
    job_id: str,
    config: AppConfig | None = None,
    dry_run_publish: bool = False,
    cleanup_temp: bool = True,
    chat_id: int | str | None = None,
) -> list[PartClip]:
    cfg = config or load_app_config()
    db = StateDB(cfg.env["DATABASE_URL"])
    record = load_pending_reviews(cfg).get(job_id)
    if not record:
        raise RuntimeError(f"Pending review not found for job_id '{job_id}'.")

    prompt_src = record.get("raw_prompt") or record.get("topic") or ""
    job = parse_job_request(prompt_src, cfg, job_id=job_id)
    job.channel_id = record.get("channel_id", job.channel_id)
    job.topic = record.get("topic", job.topic)
    job.format = record.get("format", job.format)
    job.mood = record.get("mood", job.mood)
    job.language = record.get("language", job.language)
    job.voice_gender = record.get("voice_gender", job.voice_gender)
    job.multispeaker = bool(record.get("multispeaker", job.multispeaker))

    script = ScriptPayload(**record["script"])
    parts = _deserialize_parts(record.get("parts", []))
    work_dir = Path(record.get("work_dir") or (cfg.root_dir / "work" / job_id))

    ch_cfg = cfg.get_channel(job.channel_id)
    yt_enabled = bool((ch_cfg.get("youtube") or {}).get("enabled", True))
    ig_enabled = bool((ch_cfg.get("instagram") or {}).get("enabled", True))

    yt_all_ok = True
    ig_all_ok = True

    for part in parts:
        if yt_enabled:
            yt_url = await asyncio.to_thread(
                upload_part_to_youtube_private,
                job,
                part,
                script,
                ch_cfg,
                cfg,
                dry_run_publish,
            )
            part.youtube_url = yt_url or None
            if not part.youtube_url:
                yt_all_ok = False
        else:
            yt_all_ok = False

        if ig_enabled:
            ig_video_url = _resolve_ig_video_url(part, cfg.root_dir)
            ig_url = await upload_part_to_instagram_private(
                job,
                part,
                script,
                ch_cfg,
                cfg,
                video_url=ig_video_url,
                dry_run=dry_run_publish,
            )
            part.instagram_url = ig_url or None
            if not part.instagram_url:
                ig_all_ok = False
        else:
            ig_all_ok = False

    await db.init_schema()
    if yt_all_ok:
        await db.mark_platform_done(job.job_id, "yt")
    if ig_all_ok:
        await db.mark_platform_done(job.job_id, "ig")

    targets = [str(chat_id)] if chat_id is not None else None
    summary = [
        "✅ *Published to YouTube & Instagram*",
        f"• *Job ID:* `{job.job_id}`",
        f"• *Title:* {script.title}",
    ]
    for p in parts:
        summary.append(
            f"• *{p.label}* (`{p.duration_sec:.1f}s`): "
            f"YT: {p.youtube_url or 'N/A'} | IG: {p.instagram_url or 'N/A'}"
        )
    await send_telegram_message("\n".join(summary), cfg, chat_ids=targets)

    if yt_all_ok and ig_all_ok:
        pop_pending_review(cfg, job.job_id)
        await db.delete_job_if_published(job.job_id)
        if cleanup_temp and work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)

    return parts


async def regenerate_preview_job(
    job_id: str,
    config: AppConfig | None = None,
    chat_id: int | str | None = None,
) -> list[PartClip]:
    cfg = config or load_app_config()
    db = StateDB(cfg.env["DATABASE_URL"])
    record = load_pending_reviews(cfg).get(job_id)
    if not record:
        raise RuntimeError(f"Pending review not found for job_id '{job_id}'.")

    work_dir = Path(record.get("work_dir") or (cfg.root_dir / "work" / job_id))
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    prompt_src = record.get("raw_prompt") or record.get("topic") or ""
    job = parse_job_request(prompt_src, cfg, job_id=job_id)
    job.channel_id = record.get("channel_id", job.channel_id)
    job.topic = record.get("topic", job.topic)
    job.format = record.get("format", job.format)
    job.mood = record.get("mood", job.mood)
    job.language = record.get("language", job.language)
    job.voice_gender = record.get("voice_gender", job.voice_gender)
    job.multispeaker = bool(record.get("multispeaker", job.multispeaker))

    next_attempt = int(record.get("attempt", 1)) + 1
    script, parts = await _render_preview_assets(
        job,
        cfg,
        db,
        work_dir,
        attempt=next_attempt,
        raw_prompt=prompt_src,
    )

    targets = [str(chat_id)] if chat_id is not None else None
    await send_telegram_preview(job, script, parts, cfg, attempt=next_attempt, chat_ids=targets)
    return parts


async def cancel_preview_job(
    job_id: str,
    config: AppConfig | None = None,
    chat_id: int | str | None = None,
) -> None:
    cfg = config or load_app_config()
    db = StateDB(cfg.env["DATABASE_URL"])
    record = pop_pending_review(cfg, job_id)
    work_dir = Path((record or {}).get("work_dir") or (cfg.root_dir / "work" / job_id))
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)

    await db.init_schema()
    if hasattr(db, "delete_job"):
        await db.delete_job(job_id)
    else:
        await db.delete_job_if_published(job_id)

    targets = [str(chat_id)] if chat_id is not None else None
    await send_telegram_message(
        f"🗑️ *Cancelled & Deleted*\n• Job ID: `{job_id}`\nVideo publish nahi kiya gaya aur files delete ho gayi hain.",
        cfg,
        chat_ids=targets,
    )