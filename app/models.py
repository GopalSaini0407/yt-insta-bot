from typing import Literal, Optional
from pydantic import BaseModel, Field

VideoFormat = Literal["short", "long"]
MoodName = Literal["horror", "news", "romantic", "documentary", "normal"]
VoiceGender = Literal["male", "female", "neutral"]


class JobRequest(BaseModel):
    job_id: str
    channel_id: str = "ch1"
    topic: str
    language: str = "hi"
    format: VideoFormat = "short"
    mood: MoodName = "normal"
    voice_gender: VoiceGender = "female"
    multispeaker: bool = False
    part_seconds: int = Field(default=55, ge=15, le=120)
    publish_private: bool = True


class DialogueSegment(BaseModel):
    speaker: str = "Narrator"
    gender: VoiceGender = "female"
    text: str


class SceneItem(BaseModel):
    scene_number: int
    visual_query: str
    media_type: Literal["video", "photo", "gif"] = "video"
    lines: list[DialogueSegment] = Field(default_factory=list)


class ScriptPayload(BaseModel):
    title: str
    description: str
    tags: list[str] = Field(default_factory=list)
    scenes: list[SceneItem] = Field(default_factory=list)


class PartClip(BaseModel):
    part_number: int
    label: str
    file_path: str
    duration_sec: float
    youtube_url: Optional[str] = None
    instagram_url: Optional[str] = None