"""Video library scanner service."""

import hashlib
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from ..config import settings
from ..models import Video

logger = logging.getLogger(__name__)

# yt-dlp writes "Title.f399.mp4" and "Title.temp.mp4" beside the finished file.
PARTIAL = re.compile(r"\.(f\d+(-\w+)?|temp)$", re.IGNORECASE)
# A file still being copied or downloaded keeps changing; wait until it settles.
SETTLE_SECONDS = 60


class VideoScanner:
    """Syncs the videos table with video_dir.

    Folders are shows, at any depth; the top folder names the show. Runs ffprobe
    and ffmpeg, so call it from a worker thread, never on the event loop.
    """

    def __init__(self, db: Session):
        self.db = db
        self.video_dir = Path(settings.video_dir)
        self.extensions = {f".{e}" for e in settings.allowed_video_extensions.split(",")}
        self.covers_dir = settings.covers_dir

    def scan_library(self) -> dict:
        stats = {"found": 0, "added": 0, "updated": 0, "removed": 0, "errors": 0}
        if not self.video_dir.is_dir():
            logger.warning(f"Video directory does not exist: {self.video_dir}")
            return stats

        known = {v.file_path: v for v in self.db.query(Video).all()}
        seen = set()
        for file in sorted(self.video_dir.rglob("*")):
            if (file.suffix.lower() not in self.extensions
                    or file.name.startswith(".") or PARTIAL.search(file.stem)):
                continue
            relative = str(file.relative_to(self.video_dir))
            seen.add(relative)
            stats["found"] += 1
            try:
                mtime = file.stat().st_mtime
                video = known.get(relative)
                if video and video.file_mtime == mtime:
                    continue
                if time.time() - mtime < SETTLE_SECONDS:
                    continue
                duration = self._duration(file)
                if not duration:
                    logger.warning(f"Skipping unreadable video: {relative}")
                    stats["errors"] += 1
                    continue
                stats["updated" if video else "added"] += 1
                if not video:
                    video = Video(file_path=relative)
                    self.db.add(video)
                parts = Path(relative).parts
                video.show = parts[0] if len(parts) > 1 else ""
                video.title = self._title(file.stem, video.show)
                video.file_format = file.suffix.lower().lstrip(".")
                video.file_mtime = mtime
                video.duration = duration
                video.poster_path = self._poster(file, relative, mtime, duration)
                self.db.commit()
            except Exception as e:
                logger.error(f"Error processing video {relative}: {e}")
                self.db.rollback()
                stats["errors"] += 1

        # An unmounted share looks like an empty folder. Don't take its word for it.
        if seen:
            for relative, video in known.items():
                if relative not in seen:
                    self.db.delete(video)
                    stats["removed"] += 1
            self.db.commit()

        logger.info(f"Video scan complete: {stats}")
        return stats

    @staticmethod
    def _title(stem: str, show: str) -> str:
        """Drop the "｜ Channel" that downloads repeat after the title."""
        head, sep, tail = stem.replace("｜", "|").rpartition("|")
        if sep and head.strip() and tail.strip().lower() == show.lower():
            return head.strip()
        return stem.strip()

    @staticmethod
    def _duration(file: Path) -> Optional[float]:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name:format=duration",
             "-of", "default=noprint_wrappers=1", str(file)],
            capture_output=True, text=True, timeout=60,
        ).stdout
        info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if "codec_name" not in info:
            return None
        try:
            return float(info.get("duration", ""))
        except ValueError:
            return None

    def _poster(self, file: Path, relative: str, mtime: float, duration: float) -> Optional[str]:
        """A 640px-wide JPEG: the picture saved beside the video, else a frame."""
        name = "video_" + hashlib.md5(f"{relative}|{mtime}".encode()).hexdigest() + ".jpg"
        dest = self.covers_dir / name
        if not dest.exists():
            sidecar = next((p for ext in (".jpg", ".png", ".webp")
                            if (p := file.with_suffix(ext)).is_file()), None)
            # A tenth of the way in is past the logos and the fade from black.
            source = ["-i", str(sidecar)] if sidecar else ["-ss", f"{duration * 0.1:.1f}", "-i", str(file)]
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-threads", "1", *source,
                 "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(dest)],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode or not dest.exists():
                logger.warning(f"No poster for {relative}: {result.stderr.strip()[:200]}")
                dest.unlink(missing_ok=True)
                return None
        return f"/static/covers/{name}"
