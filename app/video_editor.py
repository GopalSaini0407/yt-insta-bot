import json
import math
import shutil
import subprocess
from pathlib import Path

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.media_fetcher import SceneMedia
from app.models import JobRequest, PartClip, ScriptPayload
from app.tts_engine import TTSResult


def _run_ffmpeg(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        err_tail = (exc.stderr or "").strip().splitlines()[-8:]
        detail = "\n".join(err_tail) if err_tail else str(exc)
        raise RuntimeError(f"FFmpeg failed (exit {exc.returncode}):\n{detail}") from exc


def _probe_duration(path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    res = _run_ffmpeg(cmd)
    data = json.loads(res.stdout or "{}")
    return float(data.get("format", {}).get("duration") or 0.0)


def _pick_music(config: AppConfig, mood_folder: str) -> Path | None:
    candidates = [
        config.root_dir / "assets" / "music" / mood_folder,
        config.root_dir / "assets" / "music" / "general",
    ]
    for folder in candidates:
        if folder.exists():
            mp3s = sorted(folder.glob("*.mp3"))
            if mp3s:
                return mp3s[0]
    return None


def _escape_drawtext_path(p: Path) -> str:
    s = p.resolve().as_posix()
    return s.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _plan_segments(full_dur: float, chunk_sec: float, min_tail_sec: float = 60.0) -> list[tuple[float, float]]:
    """Return (start_sec, duration_sec) segments; absorb any tail < min_tail_sec into the previous segment."""
    if full_dur <= 120.0:
        return [(0.0, full_dur)]

    segments: list[tuple[float, float]] = []
    start_s = 0.0
    while start_s < full_dur:
        remaining = full_dur - start_s
        if remaining <= chunk_sec:
            segments.append((start_s, remaining))
            break
        segments.append((start_s, chunk_sec))
        start_s += chunk_sec

    if len(segments) >= 2 and segments[-1][1] < min_tail_sec:
        prev_start, prev_dur = segments[-2]
        _, last_dur = segments[-1]
        segments[-2] = (prev_start, prev_dur + last_dur)
        segments.pop()

    return segments


def _concat_video_clips(clip_paths: list[Path], out_path: Path, cwd: Path) -> None:
    list_file = cwd / f"{out_path.stem}_concat.txt"
    list_file.write_text(
        "\n".join(f"file '{p.resolve().as_posix()}'" for p in clip_paths),
        encoding="utf-8",
    )
    _run_ffmpeg(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            str(out_path),
        ],
        cwd=cwd,
    )


def render_videos(
    job: JobRequest,
    script: ScriptPayload,
    tts: TTSResult,
    media_items: list[SceneMedia],
    config: AppConfig,
    work_dir: Path,
) -> list[PartClip]:
    try:
        render_dir = work_dir / "render"
        render_dir.mkdir(parents=True, exist_ok=True)

        if job.format == "long":
            width, height = 1920, 1080
        else:
            width, height = 1080, 1920

        total_dur = max(tts.duration_sec, 3.0)
        items = media_items or [
            SceneMedia(
                scene_number=1,
                kind="photo",
                file_path=config.root_dir / "assets" / "fallbacks" / (
                    "fallback_16x9.png" if job.format == "long" else "fallback_9x16.png"
                ),
            )
        ]

        each_dur = max(2.0, total_dur / len(items))
        scene_clips: list[Path] = []

        for idx, item in enumerate(items, start=1):
            sc_dur = each_dur if idx < len(items) else max(1.5, total_dur - each_dur * (len(items) - 1))
            out_sc = render_dir / f"sc_{idx:02d}.mp4"
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1,fps=30,format=yuv420p"
            )
            if item.kind == "photo":
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-loop",
                    "1",
                    "-t",
                    f"{sc_dur:.2f}",
                    "-i",
                    str(item.file_path),
                    "-vf",
                    vf,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-an",
                    str(out_sc),
                ]
            else:
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(item.file_path),
                    "-t",
                    f"{sc_dur:.2f}",
                    "-vf",
                    vf,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-an",
                    str(out_sc),
                ]
            _run_ffmpeg(cmd)
            scene_clips.append(out_sc)

        concat_txt = render_dir / "scenes_concat.txt"
        concat_txt.write_text(
            "\n".join(f"file '{p.resolve().as_posix()}'" for p in scene_clips),
            encoding="utf-8",
        )

        stitched_video = render_dir / "stitched_video.mp4"
        _run_ffmpeg(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c:v",
                "copy",
                str(stitched_video),
            ]
        )

        # Mix voiceover + optional background music
        mood_cfg = config.get_mood(job.mood)
        music_path = _pick_music(config, str(mood_cfg.get("music_folder", "general")))
        music_vol = float(mood_cfg.get("music_volume", 0.12))

        mixed_audio = render_dir / "mixed_audio.mp3"
        if music_path is not None:
            _run_ffmpeg(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(tts.audio_path),
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(music_path),
                    "-filter_complex",
                    f"[1:a]volume={music_vol}[bgm];[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]",
                    "-map",
                    "[aout]",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    str(mixed_audio),
                ]
            )
        else:
            mixed_audio = tts.audio_path

        font_path = config.root_dir / "assets" / "fonts" / "NotoSansDevanagari-Bold.ttf"
        escaped_font = str(font_path.resolve()).replace("\\", "/").replace(":", "\\:")
        brand_filter = (
            f"drawtext=fontfile='{escaped_font}':text='Match Manch':"
            "fontcolor=white@0.92:fontsize=26:box=1:boxcolor=black@0.55:boxborderw=8:x=w-tw-28:y=28"
        )

        full_video = render_dir / "full_captioned.mp4"
        _run_ffmpeg(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(stitched_video),
                "-i",
                str(mixed_audio),
                "-vf",
                brand_filter,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-shortest",
                str(full_video),
            ],
            cwd=render_dir,
        )

        full_dur = max(_probe_duration(full_video), 1.0)

        if job.format == "long" or full_dur <= 120.0:
            out_name = f"{job.job_id}_long.mp4" if job.format == "long" else f"{job.job_id}_full.mp4"
            final_single = render_dir / out_name
            _run_ffmpeg(["ffmpeg", "-y", "-i", str(full_video), "-c", "copy", str(final_single)])
            return [
                PartClip(
                    part_number=1,
                    label="Full Video",
                    file_path=str(final_single),
                    duration_sec=full_dur,
                )
            ]

        # Short format (> 120s): split into parts; if last part < 60s, merge into previous part
        chunk_sec = float(max(45, min(60, job.part_seconds)))
        segments = _plan_segments(full_dur, chunk_sec=chunk_sec, min_tail_sec=60.0)

        if len(segments) == 1:
            final_single = render_dir / f"{job.job_id}_full.mp4"
            _run_ffmpeg(["ffmpeg", "-y", "-i", str(full_video), "-c", "copy", str(final_single)])
            return [
                PartClip(
                    part_number=1,
                    label="Full Video",
                    file_path=str(final_single),
                    duration_sec=full_dur,
                )
            ]

        parts: list[PartClip] = []
        font_opt = f":fontfile='{_escape_drawtext_path(font_path)}'" if font_path.exists() else ""

        for p_idx, (start_s, dur_s) in enumerate(segments, start=1):
            label = f"Part {p_idx}"
            out_part = render_dir / f"{job.job_id}_part_{p_idx}.mp4"

            drawtext = (
                f"drawtext=text='{label}'{font_opt}"
                ":fontcolor=white:fontsize=46:box=1:boxcolor=black@0.65:boxborderw=12:x=(w-text_w)/2:y=90"
            )

            # For a merged last segment (> chunk_sec), encode two sub-chunks and concat cleanly
            if dur_s > chunk_sec:
                sub_paths: list[Path] = []
                sub_start = start_s
                sub_rem = dur_s
                sub_i = 1
                while sub_rem > 0.05:
                    take = min(chunk_sec, sub_rem)
                    sub_out = render_dir / f"{job.job_id}_part_{p_idx}_sub{sub_i}.mp4"
                    _run_ffmpeg(
                        [
                            "ffmpeg",
                            "-y",
                            "-ss",
                            f"{sub_start:.2f}",
                            "-t",
                            f"{take:.2f}",
                            "-i",
                            str(full_video),
                            "-vf",
                            drawtext,
                            "-c:v",
                            "libx264",
                            "-preset",
                            "veryfast",
                            "-crf",
                            "23",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "160k",
                            str(sub_out),
                        ],
                        cwd=render_dir,
                    )
                    sub_paths.append(sub_out)
                    sub_start += take
                    sub_rem -= take
                    sub_i += 1
                _concat_video_clips(sub_paths, out_part, cwd=render_dir)
                for sp in sub_paths:
                    shutil.rmtree(sp, ignore_errors=True) if sp.is_dir() else sp.unlink(missing_ok=True)
            else:
                _run_ffmpeg(
                    [
                        "ffmpeg",
                        "-y",
                        "-ss",
                        f"{start_s:.2f}",
                        "-t",
                        f"{dur_s:.2f}",
                        "-i",
                        str(full_video),
                        "-vf",
                        drawtext,
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-crf",
                        "23",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "160k",
                        str(out_part),
                    ],
                    cwd=render_dir,
                )

            actual_dur = _probe_duration(out_part)
            parts.append(
                PartClip(
                    part_number=p_idx,
                    label=label,
                    file_path=str(out_part),
                    duration_sec=actual_dur,
                )
            )

        return parts
    except Exception as exc:
        raise StageError("video_render", f"Video rendering failed: {exc}", cause=exc) from exc