import json
import re
from typing import Any

from google import genai
from google.genai import types

from app.config_loader import AppConfig
from app.models import DialogueSegment, JobRequest, SceneItem, ScriptPayload


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]

    return json.loads(cleaned)


def _is_hindi_job(job: JobRequest) -> bool:
    lang = (job.language or "").strip().lower()
    return lang in {"hi", "hindi", "hin"}



def _desired_duration_minutes(job: JobRequest) -> int:
    attr_val = getattr(job, "target_minutes", None) or getattr(job, "duration_minutes", None)
    if isinstance(attr_val, (int, float)) and attr_val > 0:
        return int(attr_val)
    text = f"{job.topic or ''} {job.format or ''}".lower()
    m = re.search(r"(\d+)\s*(?:min|minute|minutes|m)\b", text)
    if m:
        return max(1, min(30, int(m.group(1))))
    if any(k in text for k in ("full", "documentary", "chapter", "ch1")):
        return 10
    return 1

def _outro_lines(job: JobRequest) -> list[str]:
    if _is_hindi_job(job):
        return [
            "?? ??? ??? ??? ??? ????",
            "??? ?? ?? ?????? ?? ??? ???? ?? ???? ?? ?????????? ?????",
        ]
    return [
        "You are watching Match Manch.",
        "Like and subscribe to the channel for more videos like this.",
    ]


def _fallback_script(job: JobRequest) -> ScriptPayload:
    is_hi = _is_hindi_job(job)
    outro_list = _outro_lines(job)
    outro_text = " ".join(outro_list)
    topic = (job.topic or "mystery story").strip()
    mood_low = (job.mood or "").strip().lower()

    if is_hi:
        if any(k in (topic + " " + mood_low).lower() for k in ("horror", "haunted", "ghost", "midnight", "darawni", "bhoot")):
            chunks = [
                ("dark abandoned railway station night fog", f"??? ?? ???? ??? {topic} ?? ??????? ?? ???? ?? ??? ???? ???? ???"),
                ("dim flickering station lamp night", "???? ??? ???? ?? ????????? ????? ?? ??? ????? ??? ?? ?? ????? ???? ??? ???"),
                ("empty train tracks midnight mist", "????? ??????? ?? ??? ?? ???? ???? ??? ?? ????? ???? ???? ???? ???"),
                ("old railway signal night rain", "?????? ?? ??? ????? ????-????? ?? ?? ??? ??? ?? ???? ??????? ???? ???? ???"),
                ("dark corridor station door night", "?? ?? ??? ??? ???? ????? ??, ?? ?? ????? ?? ??? ???? ??? ?????"),
                ("dark night railway platform", outro_text),
            ]
        elif any(k in (topic + " " + mood_low).lower() for k in ("love", "romantic", "pyar", "ishq", "mohabbat")):
            chunks = [
                ("couple walking sunset city street", f"{topic} ?? ????? ?? ????? ????????? ?? ???? ???? ?? ?? ??? ?? ???? ???? ???? ????"),
                ("rainy window evening cafe lights", "????? ?? ?????? ?? ???? ????? ?? ??? ?? ???? ??? ??? ?? ???? ???"),
                ("two people smiling golden hour", "??? ????? ?? ?? ??? ?? ??? ????? ???? ?? ?? ?????? ?? ??? ???"),
                ("peaceful evening park walk", "????? ??? ??? ???? ?? ?? ?? ??????? ???? ??? ???? ??? ??? ???"),
                ("sunset horizon warm light", "??? ????? ?? ????? ?? ????? ?? ??? ??? ??? ??? ???? ???"),
                ("romantic evening lights", outro_text),
            ]
        else:
            chunks = [
                ("dramatic scene moody lighting", f"?? ?? {topic} ?? ????? ?? ???? ??????? ????? ????? ?? ??? ????"),
                ("focused storytelling close up", "?? ???? ?? ?? ??? ???? ?? ?? ?? ?????? ????? ??? ???"),
                ("cinematic atmosphere moody light", "????-???? ????? ???? ???? ????? ???? ???, ?? ????? ???? ??? ???"),
                ("deep thought moody scene", "??? ?? ???-??? ???? ?????? ???? ???? ???? ???"),
                ("dramatic closing shot", "??? ?? ????? ?? ???? ????? ???"),
                ("cinematic dark background", outro_text),
            ]
    else:
        chunks = [
            ("dramatic scene moody lighting", f"Tonight we explore the story behind {topic}."),
            ("cinematic atmosphere moody light", "Every detail reveals a deeper layer of what really happened."),
            ("tension building dark scene", "As the moment unfolds, the tension grows step by step."),
            ("key turning point dramatic light", "A single turn changes everything in the story."),
            ("dramatic closing shot", " ".join(outro_list)),
        ]

    scenes = [
        SceneItem(
            scene_number=i,
            visual_query=vq,
            media_type="photo",
            lines=[
                DialogueSegment(
                    speaker="Narrator",
                    gender=job.voice_gender,
                    text=line_txt,
                )
            ],
        )
        for i, (vq, line_txt) in enumerate(chunks, start=1)
    ]
    return ScriptPayload(
        title=f"{topic} - {job.mood.title()}",
        description=f"{topic} ({job.mood}, {job.format})",
        tags=[topic, job.mood, job.format, "Match Manch"],
        scenes=scenes,
    )


def _parse_script_payload(data: dict[str, Any], job: JobRequest) -> ScriptPayload | None:
    parsed_scenes: list[SceneItem] = []
    for idx, sc in enumerate(data.get("scenes", []), start=1):
        segs: list[DialogueSegment] = []
        for ln in sc.get("lines", []):
            txt = (ln.get("text") or "").strip()
            if not txt:
                continue
            g = (ln.get("gender") or job.voice_gender).lower()
            if g not in {"male", "female", "neutral"}:
                g = job.voice_gender
            segs.append(
                DialogueSegment(
                    speaker=(ln.get("speaker") or "Narrator").strip(),
                    gender=g,  # type: ignore[arg-type]
                    text=txt,
                )
            )
        if not segs:
            continue
        m_type = (sc.get("media_type") or "photo").lower()
        if m_type not in {"video", "photo", "gif"}:
            m_type = "photo"
        english_words = " ".join(re.findall(r"[A-Za-z]+", " ".join(x.text for x in segs))[:5]).strip()
        parsed_scenes.append(
            SceneItem(
                scene_number=int(sc.get("scene_number") or idx),
                visual_query=(
                    (sc.get("visual_query") or "").strip()
                    or english_words
                    or f"{job.topic} scene {idx}"
                ).strip(),
                media_type=m_type,  # type: ignore[arg-type]
                lines=segs,
            )
        )

    if not parsed_scenes:
        return None

    outro_list = _outro_lines(job)
    all_texts = " ".join(seg.text for sc in parsed_scenes for seg in sc.lines)
    if ("match manch" not in all_texts.lower()) and ("??? ???" not in all_texts):
        last_sc = parsed_scenes[-1]
        sp = last_sc.lines[-1].speaker if last_sc.lines else "Narrator"
        gd = last_sc.lines[-1].gender if last_sc.lines else job.voice_gender
        for o_line in outro_list:
            last_sc.lines.append(DialogueSegment(speaker=sp, gender=gd, text=o_line))

    return ScriptPayload(
        title=(data.get("title") or f"{job.topic} - {job.mood.title()}").strip(),
        description=(data.get("description") or f"{job.topic} ({job.mood})").strip(),
        tags=[str(t).strip() for t in (data.get("tags") or []) if str(t).strip()][:12],
        scenes=parsed_scenes,
    )


def generate_script(job: JobRequest, config: AppConfig) -> ScriptPayload:
    api_key = (config.env.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return _fallback_script(job)

    scene_count = 6 if job.format == "short" else 8
    speaker_rule = (
        "Use 2 speakers ('Host' and 'CoHost') taking turns in dialogue."
        if job.multispeaker
        else "Use 1 narrator ('Narrator') with voice_gender matching the requested gender."
    )

    is_hi = _is_hindi_job(job)
    lang_rule = (
        "Write ALL spoken 'text' lines purely in Hindi using Devanagari script (????? ???????? ???). Do NOT write English or Romanized Hindi sentences in spoken 'text'."
        if is_hi
        else f"Write ALL spoken 'text' lines in language code '{job.language}'."
    )
    closing_rule = (
        "In the final scene, include this exact closing line in Devanagari: '?? ??? ??? ??? ??? ???? ??? ?? ?? ?????? ?? ??? ???? ?? ???? ?? ?????????? ?????'"
        if is_hi
        else "In the final scene, include this exact closing line: 'You are watching Match Manch. Like and subscribe to the channel for more videos like this.'"
    )

    prompt = (
        f"Create a video script strictly about the user's topic: '{job.topic}'.\n"
        f"Language code: '{job.language}'. Format: '{job.format}'. Mood: '{job.mood}'.\n"
        f"Requested gender: '{job.voice_gender}'. {speaker_rule}\n"
        f"Generate {scene_count} engaging scenes directly tied to '{job.topic}' with simple English stock visual_query keywords.\n"
        f"{lang_rule}\n"
        f"Target duration: {_desired_duration_minutes(job)} minutes. If format is short, write rich spoken narration across all scenes so total speech lasts around 45-55 seconds when read aloud. For long-form/documentary requests, write deep Hindi documentary narration with 4-6 lines per scene.\n"
        f"{closing_rule}\n"
        "Return ONLY valid JSON matching this exact structure:\n"
        "{\n"
        '  "title": "string",\n'
        '  "description": "string",\n'
        '  "tags": ["tag1", "tag2"],\n'
        '  "scenes": [\n'
        "    {\n"
        '      "scene_number": 1,\n'
        '      "visual_query": "short english search query",\n'
        '      "media_type": "photo",\n'
        '      "lines": [\n'
        '        {"speaker": "Narrator", "gender": "male", "text": "spoken line in requested language"}\n'
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}"
    )

    models_to_try = [
        "gemini-2.5-flash",
        "gemini-flash-latest",
        "gemini-3.5-flash-lite",
    ]

    client = genai.Client(api_key=api_key)
    for model_name in models_to_try:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.7),
            )
            raw = response.text or ""
            data = _extract_json_object(raw)
            parsed = _parse_script_payload(data, job)
            if parsed is not None:
                target_mins = _desired_duration_minutes(job)
                if target_mins >= 5 and len(parsed.scenes) < 12:
                    extra_chunks = 3
                    for ch_idx in range(2, extra_chunks + 2):
                        ch_prompt = (
                            prompt
                            + f"\nContinue chapter {ch_idx} of '{job.topic}' with fresh scenes (do NOT repeat earlier lines or outro). "
                            + "Return ONLY valid JSON with the same structure."
                        )
                        try:
                            ch_resp = client.models.generate_content(
                                model=model_name,
                                contents=ch_prompt,
                                config=types.GenerateContentConfig(temperature=0.7),
                            )
                            ch_data = _extract_json_object(ch_resp.text or "")
                            ch_parsed = _parse_script_payload(ch_data, job)
                            if ch_parsed and ch_parsed.scenes:
                                parsed.scenes.extend(ch_parsed.scenes)
                        except Exception:
                            continue
                    for i, sc in enumerate(parsed.scenes, start=1):
                        sc.scene_number = i
                return parsed
        except Exception:
            continue

    return _fallback_script(job)
