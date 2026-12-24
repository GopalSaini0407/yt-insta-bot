import logging
from pathlib import Path
from typing import Any, Iterable

import httpx

from app.config_loader import AppConfig
from app.error_handler import ErrorDetails, format_telegram_error
from app.models import JobRequest, PartClip, ScriptPayload

logger = logging.getLogger("yt_insta_bot")


def _target_chat_ids(config: AppConfig) -> list[str]:
    raw = (config.env.get("ALLOWED_TELEGRAM_USER_IDS") or "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


async def answer_callback_query(callback_query_id: str, text: str, config: AppConfig) -> None:
    token = (config.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or not callback_query_id:
        return
    url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            await client.post(url, json={"callback_query_id": callback_query_id, "text": text[:200]})
        except Exception as exc:
            logger.warning("Failed answerCallbackQuery: %s", exc)


async def send_telegram_message(text: str, config: AppConfig, chat_ids: Iterable[str] | None = None) -> None:
    token = (config.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    targets = list(chat_ids) if chat_ids is not None else _target_chat_ids(config)

    if not token or not targets:
        logger.info("Telegram notify skipped (token/chat_ids not configured):\n%s", text)
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15.0) as client:
        for cid in targets:
            try:
                await client.post(
                    url,
                    json={
                        "chat_id": cid,
                        "text": text[:4000],
                        "parse_mode": "Markdown",
                        "disable_web_page_preview": False,
                    },
                )
            except Exception as exc:
                logger.warning("Failed sending Telegram message to %s: %s", cid, exc)


async def send_telegram_video(
    video_path: Path,
    caption: str,
    config: AppConfig,
    chat_ids: Iterable[str] | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    token = (config.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    targets = list(chat_ids) if chat_ids is not None else _target_chat_ids(config)

    if not token or not targets:
        logger.info("Telegram video skipped (token/chat_ids not configured): %s", video_path)
        return

    if not video_path.exists() or video_path.stat().st_size <= 0:
        logger.warning("Telegram video missing or empty: %s", video_path)
        return

    async with httpx.AsyncClient(timeout=180.0) as client:
        for cid in targets:
            sent = False
            try:
                data: dict[str, Any] = {
                    "chat_id": cid,
                    "caption": caption[:1000],
                    "supports_streaming": "true",
                }
                if reply_markup is not None:
                    import json
                    data["reply_markup"] = json.dumps(reply_markup)

                with video_path.open("rb") as f:
                    resp = await client.post(
                        f"https://api.telegram.org/bot{token}/sendVideo",
                        data=data,
                        files={"video": (video_path.name, f, "video/mp4")},
                    )
                if resp.status_code == 200 and resp.json().get("ok"):
                    sent = True
                else:
                    logger.warning("sendVideo non-200 for %s: %s", cid, resp.text[:300])
            except Exception as exc:
                logger.warning("Failed sendVideo to %s: %s", cid, exc)

            if not sent:
                try:
                    doc_data: dict[str, Any] = {
                        "chat_id": cid,
                        "caption": caption[:1000],
                    }
                    if reply_markup is not None:
                        import json
                        doc_data["reply_markup"] = json.dumps(reply_markup)

                    with video_path.open("rb") as f:
                        doc_resp = await client.post(
                            f"https://api.telegram.org/bot{token}/sendDocument",
                            data=doc_data,
                            files={"document": (video_path.name, f, "video/mp4")},
                        )
                    if doc_resp.status_code != 200 or not doc_resp.json().get("ok"):
                        logger.warning("sendDocument non-200 for %s: %s", cid, doc_resp.text[:300])
                except Exception as exc:
                    logger.warning("Failed sendDocument to %s: %s", cid, exc)


async def send_telegram_preview(
    job: JobRequest,
    script: ScriptPayload,
    parts: list[PartClip],
    config: AppConfig,
    attempt: int = 1,
    chat_ids: Iterable[str] | None = None,
) -> None:
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ OK (Publish)", "callback_data": f"rev_ok:{job.job_id}"},
                {"text": "🔄 Change", "callback_data": f"rev_chg:{job.job_id}"},
                {"text": "❌ Cancel", "callback_data": f"rev_can:{job.job_id}"},
            ]
        ]
    }

    header = (
        f"🎬 *Preview Ready (Attempt #{attempt})*\n"
        f"• *Job ID:* `{job.job_id}`\n"
        f"• *Channel:* `{job.channel_id}` | *Topic:* {job.topic}\n"
        f"• *Title:* {script.title}"
    )
    await send_telegram_message(header, config, chat_ids=chat_ids)

    total_parts = len(parts)
    for idx, part in enumerate(parts, 1):
        raw_path = getattr(part, "file_path", None) or getattr(part, "path", None) or getattr(part, "video_path", None)
        if not raw_path:
            continue
        vpath = Path(str(raw_path))
        vcap = f"{job.job_id} | {part.label} ({part.duration_sec:.1f}s) | Attempt #{attempt}"
        markup = keyboard if idx == total_parts else None
        await send_telegram_video(vpath, vcap, config, chat_ids=chat_ids, reply_markup=markup)


async def notify_job_complete(
    job: JobRequest,
    script: ScriptPayload,
    parts: list[PartClip],
    config: AppConfig,
) -> None:
    lines = [
        "✅ *Uploads Complete*",
        f"• *Job ID:* `{job.job_id}`",
        f"• *Channel:* `{job.channel_id}` | *Format:* `{job.format}` | *Mood:* `{job.mood}`",
        f"• *Title:* {script.title}",
    ]
    for p in parts:
        lines.append(
            f"• *{p.label}* (`{p.duration_sec:.1f}s`): "
            f"YT: {p.youtube_url or 'N/A'} | IG: {p.instagram_url or 'N/A'}"
        )
    await send_telegram_message("\n".join(lines), config)
    for part in parts:
        raw_path = getattr(part, "file_path", None) or getattr(part, "path", None) or getattr(part, "video_path", None)
        if raw_path:
            vpath = Path(str(raw_path))
            vcap = f"{job.job_id} | {part.label} ({part.duration_sec:.1f}s) | {script.title}"
            await send_telegram_video(vpath, vcap, config)


async def notify_job_error(details: ErrorDetails, config: AppConfig) -> None:
    await send_telegram_message(format_telegram_error(details), config)