import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from dotenv import load_dotenv

from app.error_handler import StageError


@dataclass
class AppConfig:
    root_dir: Path
    env: dict[str, str]
    channels: list[dict[str, Any]]
    moods: dict[str, dict[str, Any]]
    voices: dict[str, Any]

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        for ch in self.channels:
            if ch.get("id") == channel_id:
                return ch
        return self.channels[0] if self.channels else {}

    def get_mood(self, mood_name: str) -> dict[str, Any]:
        return self.moods.get(mood_name, self.moods.get("normal", {}))


def _load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        raise StageError("config_load", f"Failed to read JSON config: {path}", cause=exc) from exc


def load_app_config(project_root: Path | None = None) -> AppConfig:
    root = (project_root or Path(__file__).resolve().parent.parent).resolve()
    env_file = root / ".env"
    if env_file.exists():
        load_dotenv(env_file)

    channels_data = _load_json(root / "config" / "channels.json")
    moods_data = _load_json(root / "config" / "moods.json")
    voices_data = _load_json(root / "config" / "voices.json")

    env_map = {
        "TELEGRAM_BOT_TOKEN": os.getenv("TELEGRAM_BOT_TOKEN", ""),
        "ALLOWED_TELEGRAM_USER_IDS": os.getenv("ALLOWED_TELEGRAM_USER_IDS", ""),
        "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY", ""),
        "PEXELS_API_KEY": os.getenv("PEXELS_API_KEY", ""),
        "PIXABAY_API_KEY": os.getenv("PIXABAY_API_KEY", ""),
        "DATABASE_URL": os.getenv("DATABASE_URL", f"sqlite:///{(root / 'bot_state.db').as_posix()}"),
        "DEFAULT_LANGUAGE": os.getenv("DEFAULT_LANGUAGE", "hi"),
        "DEFAULT_FORMAT": os.getenv("DEFAULT_FORMAT", "short"),
        "DEFAULT_MOOD": os.getenv("DEFAULT_MOOD", "normal"),
        "SHORT_PART_SECONDS": os.getenv("SHORT_PART_SECONDS", "55"),
        "YOUTUBE_CLIENT_SECRETS_JSON": os.getenv("YOUTUBE_CLIENT_SECRETS_JSON", ""),
        "INSTAGRAM_GRAPH_VERSION": os.getenv("INSTAGRAM_GRAPH_VERSION", "v22.0"),
        "GITHUB_PAT": os.getenv("GITHUB_PAT", ""),
        "GITHUB_REPO": os.getenv("GITHUB_REPO", ""),
    }

    return AppConfig(
        root_dir=root,
        env=env_map,
        channels=channels_data.get("channels", []),
        moods=moods_data.get("moods", {}),
        voices=voices_data,
    )