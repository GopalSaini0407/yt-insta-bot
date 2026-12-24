import asyncio
import json
import re as _re
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

import edge_tts

from app.config_loader import AppConfig
from app.error_handler import StageError
from app.models import JobRequest, ScriptPayload


@dataclass
class TTSResult:
    audio_path: Path
    srt_path: Path
    duration_sec: float


def _has_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in (text or ""))


def _resolve_line_lang(job_lang: str, text: str) -> str:
    low = (job_lang or "").strip().lower()
    if low in {"hi", "hindi", "hin"} or _has_devanagari(text):
        return "hi"
    return job_lang or "en"


def _pick_voice(config: AppConfig, lang: str, gender: str, speaker_idx: int) -> str:
    langs = config.voices.get("languages", {})
    lang_pool = langs.get(lang) or langs.get("hi") or {}
    gender_voices = lang_pool.get(gender) or lang_pool.get("female") or lang_pool.get("male") or []
    if not gender_voices:
        return "hi-IN-SwaraNeural"
    return gender_voices[speaker_idx % len(gender_voices)]


def _format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    minutes = rem // 60_000
    rem = rem % 60_000
    secs = rem // 1000
    millis = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _write_silence_wav(wav_path: Path, duration_sec: float, sample_rate: int = 24000) -> None:
    frames = max(1, int(round(duration_sec * sample_rate)))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frames)


def _probe_duration_sec(media_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(media_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout or "{}")
    return float(data.get("format", {}).get("duration") or 0.0)


def _clean_tts_text(raw: str) -> str:
    cleaned = (raw or "").strip()
    cleaned = cleaned.replace("\u0964", ". ").replace("\u0965", ". ")
    cleaned = _re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = _re.sub(r"[^\u0900-\u097fA-Za-z0-9\s.,!?;:'\-]", "", cleaned)
    cleaned = _re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _split_chunks_for_tts(text: str, max_len: int = 180) -> list[str]:
    text = (text or "").strip()
    if len(text) <= max_len:
        return [text] if text else []
    parts = [p.strip() for p in _re.split(r"(?<=[.!?।])\s+", text) if p.strip()]
    chunks: list[str] = []
    cur = ""
    for p in parts:
        if len(p) > max_len:
            words = p.split()
            w_cur = ""
            for w in words:
                cand = f"{w_cur} {w}".strip()
                if len(cand) <= max_len:
                    w_cur = cand
                else:
                    if w_cur:
                        chunks.append(w_cur)
                    w_cur = w
            if w_cur:
                p = w_cur
            else:
                continue
        cand = f"{cur} {p}".strip() if cur else p
        if len(cand) <= max_len:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


async def _synth_line_mp3(text: str, voice: str, rate: str, pitch: str, out_mp3: Path, retries: int = 2) -> None:
    prepared = _clean_tts_text(text) or text.strip()
    text_candidates = [prepared]
    chunks = _split_chunks_for_tts(prepared, max_len=110)
    if len(chunks) > 1:
        text_candidates.extend(chunks)

    style_candidates = [(rate, pitch)]
    if (rate, pitch) != ("+0%", "+0Hz"):
        style_candidates.append(("+0%", "+0Hz"))

    last_err: Exception | None = None
    for r_val, p_val in style_candidates:
        for cand in text_candidates:
            for attempt in range(1, retries + 1):
                try:
                    if out_mp3.exists():
                        out_mp3.unlink()
                    comm = edge_tts.Communicate(text=cand, voice=voice, rate=r_val, pitch=p_val)
                    await comm.save(str(out_mp3))
                    if out_mp3.exists() and out_mp3.stat().st_size > 512:
                        return
                    raise RuntimeError("Empty audio file produced by edge_tts.")
                except Exception as exc:
                    last_err = exc
                    if attempt < retries:
                        await asyncio.sleep(0.8 * attempt)
    assert last_err is not None
    raise last_err


def _concat_mp3_files(mp3_files: list[Path], out_mp3: Path) -> bool:
    if not mp3_files:
        return False
    if len(mp3_files) == 1:
        shutil.copyfile(mp3_files[0], out_mp3)
        return out_mp3.exists() and out_mp3.stat().st_size > 512

    list_path = out_mp3.with_suffix(".concat.txt")
    list_path.write_text("\n".join(f"file '{p.resolve().as_posix()}'" for p in mp3_files), encoding="utf-8")
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_path),
                "-c:a",
                "libmp3lame",
                "-q:a",
                "4",
                str(out_mp3),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out_mp3.exists() and out_mp3.stat().st_size > 512
    except Exception:
        return False
    finally:
        list_path.unlink(missing_ok=True)


def _try_gtts_mp3(text: str, lang: str, out_mp3: Path) -> bool:
    try:
        from gtts import gTTS  # type: ignore
    except Exception as exc:
        print(f"[TTS] gTTS import failed: {exc}")
        return False

    g_lang = "hi" if lang == "hi" else "en"
    chunks = _split_chunks_for_tts(text, max_len=220) or [text]
    part_files: list[Path] = []
    last_exc: Exception | None = None

    try:
        for idx, chunk in enumerate(chunks):
            part_mp3 = out_mp3.with_name(f"{out_mp3.stem}.gtts_{idx}.mp3")
            ok = False
            for kwargs in ({"tld": "co.in"}, {}):
                try:
                    if part_mp3.exists():
                        part_mp3.unlink()
                    gTTS(text=chunk, lang=g_lang, **kwargs).save(str(part_mp3))
                    if part_mp3.exists() and part_mp3.stat().st_size > 512:
                        ok = True
                        break
                except Exception as exc:
                    last_exc = exc
            if not ok:
                return False
            part_files.append(part_mp3)

        if out_mp3.exists():
            out_mp3.unlink()
        return _concat_mp3_files(part_files, out_mp3)
    except Exception as exc:
        last_exc = exc
        return False
    finally:
        for p in part_files:
            p.unlink(missing_ok=True)
        if last_exc is not None and not (out_mp3.exists() and out_mp3.stat().st_size > 512):
            print(f"[TTS] gTTS error: {last_exc}")


def _try_espeak_mp3(text: str, lang: str, out_mp3: Path) -> bool:
    espeak_bin = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak_bin:
        return False
    fallback_wav = out_mp3.with_suffix(".espeak.wav")
    voice = "hi" if lang == "hi" else "en-us"
    try:
        subprocess.run(
            [espeak_bin, "-v", voice, "-w", str(fallback_wav), text],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if fallback_wav.exists() and fallback_wav.stat().st_size > 512:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(fallback_wav), "-c:a", "libmp3lame", "-q:a", "4", str(out_mp3)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return out_mp3.exists() and out_mp3.stat().st_size > 512
    except Exception:
        return False
    finally:
        fallback_wav.unlink(missing_ok=True)
    return False


def _try_windows_sapi_mp3(text: str, out_mp3: Path) -> bool:
    if sys.platform != "win32" or not shutil.which("powershell"):
        return False
    fallback_wav = out_mp3.with_suffix(".fallback.wav")
    wav_q = str(fallback_wav.resolve()).replace("'", "''")
    txt_q = text.replace("'", "''")
    ps_cmd = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$hi = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'hi*' } | Select-Object -First 1; "
        "if (-not $hi) { exit 2 }; "
        "$s.SelectVoice($hi.VoiceInfo.Name); "
        "$s.SetOutputToWaveFile('" + wav_q + "'); "
        "$s.Speak('" + txt_q + "'); "
        "$s.Dispose()"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 2:
            return False
        if fallback_wav.exists() and fallback_wav.stat().st_size > 1024:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(fallback_wav), "-c:a", "libmp3lame", "-q:a", "4", str(out_mp3)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return out_mp3.exists() and out_mp3.stat().st_size > 512
    except Exception:
        return False
    finally:
        fallback_wav.unlink(missing_ok=True)
    return False


async def synthesize_voiceover(job: JobRequest, script: ScriptPayload, config: AppConfig, work_dir: Path) -> TTSResult:
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        mood_cfg = config.get_mood(job.mood)
        rate = str(mood_cfg.get("tts_rate", "+0%"))
        pitch = str(mood_cfg.get("tts_pitch", "+0Hz"))
        gap_sec = float(config.voices.get("turn_gap_ms", 250)) / 1000.0

        gap_wav = work_dir / "gap_250ms.wav"
        _write_silence_wav(gap_wav, gap_sec)

        speaker_map: dict[str, int] = {}
        segment_wavs: list[Path] = []
        srt_entries: list[tuple[float, float, str]] = []
        cursor_sec = 0.0
        line_counter = 0

        for scene in script.scenes:
            for seg in scene.lines:
                line_counter += 1
                line_lang = _resolve_line_lang(job.language, seg.text)
                if job.multispeaker:
                    if seg.speaker not in speaker_map:
                        speaker_map[seg.speaker] = len(speaker_map)
                    voice_idx = speaker_map[seg.speaker]
                    voice = _pick_voice(config, line_lang, seg.gender, voice_idx)
                else:
                    voice = _pick_voice(config, line_lang, job.voice_gender, 0)

                raw_mp3 = work_dir / f"line_{line_counter:03d}.mp3"
                norm_wav = work_dir / f"line_{line_counter:03d}_norm.wav"

                if line_counter > 1:
                    await asyncio.sleep(0.25)

                clean_line = _clean_tts_text(seg.text) or seg.text.strip()
                synthesized = False

                try:
                    await _synth_line_mp3(seg.text, voice=voice, rate=rate, pitch=pitch, out_mp3=raw_mp3)
                    synthesized = raw_mp3.exists() and raw_mp3.stat().st_size > 512
                except Exception as exc:
                    print(f"[TTS] primary failed for line_{line_counter:03d} ({voice}): {exc}")
                    alt_voices = [v for v in ("hi-IN-MadhurNeural", "hi-IN-SwaraNeural") if v != voice]
                    for alt_voice in alt_voices:
                        for delay in (0.6, 1.4):
                            try:
                                if raw_mp3.exists():
                                    raw_mp3.unlink()
                                comm = edge_tts.Communicate(text=clean_line, voice=alt_voice, rate="+0%", pitch="+0Hz")
                                await comm.save(str(raw_mp3))
                                if raw_mp3.exists() and raw_mp3.stat().st_size > 512:
                                    synthesized = True
                                    print(f"[TTS] alt voice succeeded for line_{line_counter:03d}: {alt_voice}")
                                    break
                            except Exception as alt_exc:
                                print(f"[TTS] alt voice {alt_voice} failed for line_{line_counter:03d}: {alt_exc}")
                                await asyncio.sleep(delay)
                        if synthesized:
                            break

                if not synthesized:
                    synthesized = _try_gtts_mp3(clean_line, line_lang, raw_mp3)
                    if synthesized:
                        print(f"[TTS] gTTS fallback succeeded for line_{line_counter:03d}")

                if not synthesized:
                    synthesized = _try_espeak_mp3(clean_line, line_lang, raw_mp3)
                    if synthesized:
                        print(f"[TTS] espeak fallback succeeded for line_{line_counter:03d}")

                if not synthesized:
                    synthesized = _try_windows_sapi_mp3(clean_line, raw_mp3)
                    if synthesized:
                        print(f"[TTS] SAPI fallback succeeded for line_{line_counter:03d}")

                if not synthesized:
                    raw_mp3.unlink(missing_ok=True)
                    est_dur = max(2.0, min(12.0, len(clean_line.split()) * 0.45))
                    _write_silence_wav(norm_wav, est_dur)
                    print(f"[TTS] fallback silence used for line_{line_counter:03d} ({est_dur:.1f}s)")
                else:
                    try:
                        subprocess.run(
                            [
                                "ffmpeg",
                                "-y",
                                "-i",
                                str(raw_mp3),
                                "-af",
                                "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=24000",
                                "-ac",
                                "1",
                                "-c:a",
                                "pcm_s16le",
                                str(norm_wav),
                            ],
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                    except Exception:
                        subprocess.run(
                            [
                                "ffmpeg",
                                "-y",
                                "-i",
                                str(raw_mp3),
                                "-ac",
                                "1",
                                "-ar",
                                "24000",
                                "-c:a",
                                "pcm_s16le",
                                str(norm_wav),
                            ],
                            capture_output=True,
                            text=True,
                            check=True,
                        )

                dur = _probe_duration_sec(norm_wav)
                start_t = cursor_sec
                end_t = cursor_sec + dur
                caption_text = f"[{seg.speaker}] {seg.text}" if job.multispeaker else seg.text
                srt_entries.append((start_t, end_t, caption_text))

                segment_wavs.append(norm_wav)
                cursor_sec = end_t

                if job.multispeaker and gap_sec > 0:
                    segment_wavs.append(gap_wav)
                    cursor_sec += gap_sec

        if not segment_wavs:
            raise ValueError("No spoken dialogue lines found in script.")

        concat_list = work_dir / "audio_concat.txt"
        concat_lines = [f"file '{p.resolve().as_posix()}'" for p in segment_wavs]
        concat_list.write_text("\n".join(concat_lines), encoding="utf-8")

        final_audio = work_dir / "voiceover.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(final_audio),
            ],
            capture_output=True,
            text=True,
            check=True,
        )

        srt_path = work_dir / "captions.srt"
        srt_blocks: list[str] = []
        for idx, (s_t, e_t, c_txt) in enumerate(srt_entries, start=1):
            srt_blocks.append(f"{idx}\n{_format_srt_time(s_t)} --> {_format_srt_time(e_t)}\n{c_txt}\n")
        srt_path.write_text("\n".join(srt_blocks), encoding="utf-8")

        total_dur = _probe_duration_sec(final_audio)
        return TTSResult(audio_path=final_audio, srt_path=srt_path, duration_sec=total_dur)
    except Exception as exc:
        raise StageError("tts_gen", f"TTS synthesis failed: {exc}", cause=exc) from exc