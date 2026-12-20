import asyncio
import logging
import uuid
from typing import Any

import httpx

from app.config_loader import AppConfig, load_app_config
from app.pipeline import run_pipeline
from app.prompt_parser import parse_job_request

logger = logging.getLogger("yt_insta_bot")


def is_user_allowed(user_id: int | str | None, config: AppConfig) -> bool:
    raw = (config.env.get("ALLOWED_TELEGRAM_USER_IDS") or "").strip()
    if not raw:
        return True
    allowed = {x.strip() for x in raw.split(",") if x.strip()}
    return str(user_id or "") in allowed


async def trigger_github_workflow(raw_prompt: str, job_id: str, config: AppConfig) -> bool:
    pat = (config.env.get("GITHUB_PAT") or "").strip()
    repo = (config.env.get("GITHUB_REPO") or "").strip()
    if not pat or not repo:
        return False

    url = f"https://api.github.com/repos/{repo}/dispatches"
    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {
        "event_type": "run-video-pipeline",
        "client_payload": {
            "job_id": job_id,
            "prompt": raw_prompt,
        },
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        return resp.status_code in {200, 201, 204}


async def handle_telegram_update(update: dict[str, Any], config: AppConfig | None = None) -> str:
    cfg = config or load_app_config()
    msg = update.get("message") or update.get("edited_message") or {}
    text = (msg.get("text") or "").strip()
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")

    if not text or chat_id is None:
        return "ignored"

    if not is_user_allowed(user_id, cfg):
        return "unauthorized"

    low = text.lower()
    if low.startswith("/start") or low.startswith("/help"):
        help_msg = (
            "🎬 *Video Pipeline Bot Ready*\n"
            "• `/generate ch1 dhoni documentary hindi female short`\n"
            "• `/doc ch3 space mystery english long multi`\n"
            "• `/status` — Check config & channels"
        )
        await _reply_text(chat_id, help_msg, cfg)
        return "help_sent"

    if low.startswith("/status"):
        status_msg = (
            f"📊 *Bot Status*\n"
            f"• Channels configured: `{len(cfg.channels)}`\n"
            f"• Moods available: `{', '.join(cfg.moods.keys())}`"
        )
        await _reply_text(chat_id, status_msg, cfg)
        return "status_sent"

    job_id = f"job_{uuid.uuid4().hex[:8]}"
    parsed = parse_job_request(text, cfg, job_id=job_id)

    dispatched = await trigger_github_workflow(text, parsed.job_id, cfg)
    if dispatched:
        await _reply_text(
            chat_id,
            f"🚀 *Queued on GitHub Actions*\n• Job ID: `{parsed.job_id}`\n• Channel: `{parsed.channel_id}` | Topic: *{parsed.topic}*",
            cfg,
        )
        return f"dispatched:{parsed.job_id}"

    # Local / direct async execution fallback when GitHub dispatch is not configured
    await _reply_text(
        chat_id,
        f"⚙️ *Running Locally*\n• Job ID: `{parsed.job_id}`\n• Channel: `{parsed.channel_id}` | Topic: *{parsed.topic}*",
        cfg,
    )
    asyncio.create_task(run_pipeline(text, config=cfg, job_id=parsed.job_id, dry_run_publish=False))
    return f"started_local:{parsed.job_id}"


async def _reply_text(chat_id: int | str, text: str, config: AppConfig) -> None:
    token = (config.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        logger.info("Reply to %s: %s", chat_id, text)
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"})