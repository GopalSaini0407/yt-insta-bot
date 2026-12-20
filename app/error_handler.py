import logging
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("yt_insta_bot")


class StageError(RuntimeError):
    """Wrap an error with the pipeline stage where it occurred."""

    def __init__(self, stage: str, message: str, cause: Optional[BaseException] = None):
        super().__init__(message)
        self.stage = stage
        self.__cause__ = cause


@dataclass
class ErrorDetails:
    job_id: Optional[str]
    stage: str
    folder: str
    file_name: str
    file_path: str
    line_number: int
    function_name: str
    error_type: str
    message: str
    short_trace: str


def inspect_exception(
    exc: BaseException,
    stage: str = "unknown",
    job_id: Optional[str] = None,
    project_root: Optional[Path] = None,
) -> ErrorDetails:
    root = (project_root or Path(__file__).resolve().parent.parent).resolve()
    effective_stage = exc.stage if isinstance(exc, StageError) else stage
    target_exc = exc.__cause__ if (isinstance(exc, StageError) and exc.__cause__ is not None) else exc
    tb_frames = traceback.extract_tb(target_exc.__traceback__)

    chosen_frame = None
    for frame in reversed(tb_frames):
        frame_path = Path(frame.filename).resolve()
        if root in frame_path.parents or frame_path == root:
            chosen_frame = frame
            break

    if chosen_frame is None and tb_frames:
        chosen_frame = tb_frames[-1]

    if chosen_frame is not None:
        abs_path = Path(chosen_frame.filename).resolve()
        try:
            rel_path = abs_path.relative_to(root)
            rel_str = rel_path.as_posix()
            folder = rel_path.parent.as_posix() if str(rel_path.parent) != "." else "."
        except ValueError:
            rel_str = abs_path.as_posix()
            folder = abs_path.parent.as_posix()

        file_name = abs_path.name
        line_number = chosen_frame.lineno or 0
        function_name = chosen_frame.name
    else:
        rel_str = "unknown"
        folder = "unknown"
        file_name = "unknown"
        line_number = 0
        function_name = "unknown"

    compact_stack = "".join(traceback.format_list(tb_frames[-3:])).strip()

    return ErrorDetails(
        job_id=job_id,
        stage=effective_stage,
        folder=folder,
        file_name=file_name,
        file_path=rel_str,
        line_number=line_number,
        function_name=function_name,
        error_type=type(target_exc).__name__,
        message=str(target_exc).strip() or repr(target_exc),
        short_trace=compact_stack,
    )


def format_telegram_error(details: ErrorDetails) -> str:
    lines = [
        "⚠️ *Bot Pipeline Error*",
        f"• *Job ID:* `{details.job_id or 'N/A'}`",
        f"• *Stage:* `{details.stage}`",
        f"• *Folder:* `{details.folder}`",
        f"• *File:* `{details.file_name}` (`{details.file_path}`)",
        f"• *Line:* `{details.line_number}` in `{details.function_name}()`",
        f"• *Error:* `{details.error_type}: {details.message[:300]}`",
    ]
    return "\n".join(lines)


def log_error(details: ErrorDetails) -> None:
    logger.error(
        "job=%s stage=%s folder=%s file=%s line=%s func=%s type=%s msg=%s\n%s",
        details.job_id or "N/A",
        details.stage,
        details.folder,
        details.file_path,
        details.line_number,
        details.function_name,
        details.error_type,
        details.message,
        details.short_trace,
    )