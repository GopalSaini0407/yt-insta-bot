import re
import uuid
from typing import Any

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.models import JobRequest, MoodName, VideoFormat, VoiceGender

VALID_MOODS: set[str] = {"horror", "news", "romantic", "documentary", "normal"}
VALID_FORMATS: set[str] = {"short", "long"}
VALID_GENDERS: set[str] = {"male", "female", "neutral"}

LANG_ALIASES: dict[str, str] = {
    "hi": "hi",
    "hindi": "hi",
    "hinglish": "hi",
    "en": "en",
    "eng": "en",
    "english": "en",
}

COMMAND_MOOD_MAP: dict[str, MoodName] = {
    "/doc": "documentary",
    "/documentary": "documentary",
    "/news": "news",
    "/horror": "horror",
    "/romantic": "romantic",
}


def parse_job_request(raw_text: str, config: AppConfig, job_id: str | None = None) -> JobRequest:
    try:
        text = (raw_text or "").strip()
        if not text:
            raise ValueError("Empty prompt text cannot be parsed.")

        tokens = text.split()
        cmd_mood: MoodName | None = None

        first_lower = tokens[0].lower()
        if first_lower in COMMAND_MOOD_MAP:
            cmd_mood = COMMAND_MOOD_MAP[first_lower]
            tokens = tokens[1:]
        elif first_lower.startswith("/generate") or first_lower.startswith("/gen"):
            tokens = tokens[1:]

        channel_id: str | None = None
        language: str | None = None
        fmt: VideoFormat | None = None
        mood: MoodName | None = cmd_mood
        gender: VoiceGender | None = None
        multispeaker = False
        topic_tokens: list[str] = []

        for tok in tokens:
            low = tok.lower()

            # key=value style support
            if "=" in low and not low.startswith("http"):
                k, v = low.split("=", 1)
                if k in {"ch", "channel", "channel_id"} and v:
                    channel_id = v
                    continue
                if k in {"lang", "language"} and v in LANG_ALIASES:
                    language = LANG_ALIASES[v]
                    continue
                if k in {"fmt", "format"} and v in VALID_FORMATS:
                    fmt = v  # type: ignore[assignment]
                    continue
                if k == "mood" and v in VALID_MOODS:
                    mood = v  # type: ignore[assignment]
                    continue
                if k in {"voice", "gender"} and v in VALID_GENDERS:
                    gender = v  # type: ignore[assignment]
                    continue
                if k in {"multi", "multispeaker"}:
                    multispeaker = v in {"1", "true", "yes", "on"}
                    continue

            if re.fullmatch(r"ch[1-5]", low):
                channel_id = low
            elif low in LANG_ALIASES and language is None:
                language = LANG_ALIASES[low]
            elif low in VALID_FORMATS and fmt is None:
                fmt = low  # type: ignore[assignment]
            elif low in VALID_MOODS and mood is None:
                mood = low  # type: ignore[assignment]
            elif low in VALID_GENDERS and gender is None:
                gender = low  # type: ignore[assignment]
            elif low in {"multi", "multispeaker", "dialogue", "dialogues"}:
                multispeaker = True
            else:
                topic_tokens.append(tok)

        topic = " ".join(topic_tokens).strip()
        if not topic:
            raise ValueError("Topic could not be found in prompt.")

        ch_cfg: dict[str, Any] = config.get_channel(channel_id or "ch1")
        resolved_channel_id = ch_cfg.get("id", channel_id or "ch1")
        resolved_lang = language or ch_cfg.get("default_language") or config.env.get("DEFAULT_LANGUAGE", "hi")
        resolved_fmt: VideoFormat = fmt or ch_cfg.get("default_format") or config.env.get("DEFAULT_FORMAT", "short")  # type: ignore[assignment]
        resolved_mood: MoodName = mood or ch_cfg.get("default_mood") or config.env.get("DEFAULT_MOOD", "normal")  # type: ignore[assignment]
        resolved_gender: VoiceGender = gender or ("female" if resolved_mood in {"romantic", "normal"} else "male")

        mood_cfg = config.get_mood(resolved_mood)
        part_seconds = int(
            mood_cfg.get("part_seconds")
            or ch_cfg.get("part_seconds")
            or config.env.get("SHORT_PART_SECONDS", "55")
        )

        return JobRequest(
            job_id=job_id or f"job_{uuid.uuid4().hex[:10]}",
            channel_id=resolved_channel_id,
            topic=topic,
            language=resolved_lang,
            format=resolved_fmt,
            mood=resolved_mood,
            voice_gender=resolved_gender,
            multispeaker=multispeaker,
            part_seconds=part_seconds,
            publish_private=True,
        )
    except Exception as exc:
        raise StageError("prompt_parse", f"Failed to parse prompt '{raw_text}': {exc}", cause=exc) from exc