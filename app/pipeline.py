import asyncio
import shutil
from pathlib import Path

from app.config_loader import AppConfig, load_app_config
from app.db import StateDB
from app.error_handler import ErrorDetails, StageError, inspect_exception, log_error
from app.media_fetcher import fetch_scene_media
from app.models import JobRequest, PartClip
from app.notifier import notify_job_complete, notify_job_error
from app.prompt_parser import parse_job_request
from app.publisher_ig import upload_part_to_instagram_private
from app.publisher_yt import upload_part_to_youtube_private
from app.script_gen import generate_script
from app.tts_engine import synthesize_voiceover
from app.video_editor import render_videos


def _resolve_ig_video_url(part, project_root: Path) -> str | None:
    import os
    from urllib.parse import quote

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


async def run_pipeline(
    raw_prompt: str,
    config: AppConfig | None = None,
    job_id: str | None = None,
    dry_run_publish: bool = False,
    cleanup_temp: bool = True,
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
            meta={"language": job.language, "multispeaker": job.multispeaker},
        )
        if not is_new:
            raise StageError("db_create_job", f"Duplicate job_id '{job.job_id}' already in progress.")

        current_stage = "script_gen"
        script = await asyncio.to_thread(generate_script, job, cfg)

        current_stage = "tts_gen"
        tts = await synthesize_voiceover(job, script, cfg, work_dir)

        current_stage = "media_fetch"
        media_items = await fetch_scene_media(job, script.scenes, cfg, work_dir)

        current_stage = "video_render"
        parts = await asyncio.to_thread(render_videos, job, script, tts, media_items, cfg, work_dir)

        ch_cfg = cfg.get_channel(job.channel_id)
        yt_enabled = bool((ch_cfg.get("youtube") or {}).get("enabled", True))
        ig_enabled = bool((ch_cfg.get("instagram") or {}).get("enabled", True))

        yt_all_ok = True
        ig_all_ok = True

        for part in parts:
            if yt_enabled:
                current_stage = "yt_upload"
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
                current_stage = "ig_upload"
                ig_video_url = _resolve_ig_video_url(part, Path(__file__).resolve().parent.parent)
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

        if yt_all_ok:
            current_stage = "db_update_yt"
            await db.mark_platform_done(job.job_id, "yt")
        if ig_all_ok:
            current_stage = "db_update_ig"
            await db.mark_platform_done(job.job_id, "ig")

        current_stage = "notify"
        await notify_job_complete(job, script, parts, cfg)

        if yt_all_ok and ig_all_ok:
            current_stage = "db_cleanup"
            await db.delete_job_if_published(job.job_id)
            if cleanup_temp and work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)

        return parts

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