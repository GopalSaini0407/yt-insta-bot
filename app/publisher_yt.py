import json
import os
from pathlib import Path
from typing import Any

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.models import JobRequest, PartClip, ScriptPayload


def _load_yt_credentials(channel_cfg: dict[str, Any], config: AppConfig) -> Credentials:
    yt_cfg = channel_cfg.get("youtube") or {}
    token_env = yt_cfg.get("token_env") or ""
    raw_token = (os.getenv(token_env) if token_env else "") or (config.env.get("YOUTUBE_CLIENT_SECRETS_JSON") or "")

    if not raw_token:
        raise RuntimeError(
            f"YouTube token/credentials missing for channel '{channel_cfg.get('id')}' "
            f"(expected env '{token_env}' or YOUTUBE_CLIENT_SECRETS_JSON)."
        )

    token_path = Path(raw_token)
    if token_path.exists():
        data = json.loads(token_path.read_text(encoding="utf-8"))
    else:
        data = json.loads(raw_token)

    creds = Credentials.from_authorized_user_info(
        data,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    if not creds.valid and creds.refresh_token:
        from google.auth.transport.requests import Request
        creds.refresh(Request())
    return creds


def upload_part_to_youtube_private(
    job: JobRequest,
    part: PartClip,
    script: ScriptPayload,
    channel_cfg: dict[str, Any],
    config: AppConfig,
    dry_run: bool = False,
) -> str:
    try:
        if dry_run:
            return f"https://youtu.be/DRYRUN_{job.job_id}_p{part.part_number}"

        yt_cfg = channel_cfg.get("youtube") or {}
        if not yt_cfg.get("enabled", True):
            return ""

        video_path = Path(part.file_path)
        if not video_path.exists():
            raise FileNotFoundError(f"Rendered video file not found: {video_path}")

        creds = _load_yt_credentials(channel_cfg, config)
        youtube = build("youtube", "v3", credentials=creds)

        title_suffix = f" ({part.label})" if job.format == "short" else ""
        title = f"{script.title}{title_suffix}"[:100]
        description = f"{script.description}\n\n{part.label}".strip()[:4900]

        body = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": script.tags[:15],
                "categoryId": "22",
            },
            "status": {
                "privacyStatus": str(yt_cfg.get("privacy_status") or "private").strip().lower() or "private",
                "selfDeclaredMadeForKids": False,
            },
        }

        media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

        response = None
        while response is None:
            _, response = request.next_chunk()

        video_id = response.get("id")
        if not video_id:
            raise RuntimeError("YouTube upload completed without returning a video ID.")
        return f"https://youtu.be/{video_id}"
    except Exception as exc:
        raise StageError(
            "yt_upload",
            f"YouTube private upload failed for {part.label} ({job.job_id}): {exc}",
            cause=exc,
        ) from exc