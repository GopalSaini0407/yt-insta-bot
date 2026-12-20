import asyncio
import os
from typing import Any

import httpx

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.models import JobRequest, PartClip, ScriptPayload


async def _wait_for_container_ready(
    client: httpx.AsyncClient,
    creation_id: str,
    access_token: str,
    version: str,
    max_attempts: int = 90,
    poll_interval: float = 3.0,
) -> None:
    status_url = f"https://graph.facebook.com/{version}/{creation_id}"
    last_code = ""
    last_status = ""
    for _ in range(max_attempts):
        resp = await client.get(
            status_url,
            params={"fields": "status_code,status", "access_token": access_token},
        )
        resp.raise_for_status()
        data = resp.json() or {}
        code = str(data.get("status_code") or "").upper()
        status_msg = str(data.get("status") or "")
        err_msg = str(data.get("error_message") or "")
        last_code, last_status = code, status_msg
        if code == "FINISHED":
            return
        if code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(
                f"Instagram container {creation_id} failed ({code}): {status_msg} | {err_msg}"
            )
        await asyncio.sleep(poll_interval)
    raise RuntimeError(
        f"Instagram container {creation_id} timed out waiting for FINISHED status "
        f"(last={last_code or 'UNKNOWN'}: {last_status})."
    )


async def upload_part_to_instagram_private(
    job: JobRequest,
    part: PartClip,
    script: ScriptPayload,
    channel_cfg: dict[str, Any],
    config: AppConfig,
    video_url: str | None = None,
    dry_run: bool = False,
) -> str:
    try:
        if dry_run:
            return f"https://www.instagram.com/reel/DRYRUN_{job.job_id}_p{part.part_number}/"

        ig_cfg = channel_cfg.get("instagram") or {}
        if not ig_cfg.get("enabled", True):
            return ""

        ig_user_id = (ig_cfg.get("ig_user_id") or "").strip()
        token_env = (ig_cfg.get("token_env") or "").strip()
        access_token = (os.getenv(token_env) if token_env else "").strip()

        if not ig_user_id or ig_user_id.startswith("IG_USER_") or not access_token:
            raise RuntimeError(
                f"Instagram credentials missing for channel '{channel_cfg.get('id')}' "
                f"(ig_user_id='{ig_user_id}', env='{token_env}')."
            )

        if not video_url:
            raise RuntimeError(
                "Instagram Graph API video upload requires a publicly reachable video_url."
            )

        version = config.env.get("INSTAGRAM_GRAPH_VERSION", "v22.0")
        caption = f"{script.title} - {part.label}\n\n{script.description}".strip()[:2200]
        base_url = f"https://graph.facebook.com/{version}/{ig_user_id}"

        async with httpx.AsyncClient(timeout=60.0) as client:
            create_resp = await client.post(
                f"{base_url}/media",
                params={
                    "media_type": "REELS",
                    "video_url": video_url,
                    "caption": caption,
                    "access_token": access_token,
                },
            )
            create_resp.raise_for_status()
            creation_id = (create_resp.json() or {}).get("id")
            if not creation_id:
                raise RuntimeError("Instagram media container creation returned no ID.")

            await _wait_for_container_ready(client, str(creation_id), access_token, version)

            pub_resp = await client.post(
                f"{base_url}/media_publish",
                params={
                    "creation_id": creation_id,
                    "access_token": access_token,
                },
            )
            pub_resp.raise_for_status()
            media_id = (pub_resp.json() or {}).get("id") or str(creation_id)
            return f"ig://media/{media_id}"
    except Exception as exc:
        raise StageError(
            "ig_upload",
            f"Instagram upload failed for {part.label} ({job.job_id}): {exc}",
            cause=exc,
        ) from exc
