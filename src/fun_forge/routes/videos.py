"""Video routes."""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models import Video
from ..services.video_scanner import VideoScanner
from ..templating import templates

router = APIRouter(prefix="/videos")

MEDIA_TYPES = {"mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm"}


@router.get("/", response_class=HTMLResponse)
def videos_home(request: Request, db: Session = Depends(get_db)):
    """Every video as one picture tile, shows kept together."""
    videos = db.query(Video).order_by(Video.show, Video.title).all()
    return templates.TemplateResponse(
        request, "videos/index.html", {"title": "Videos", "videos": videos}
    )


@router.get("/stream/{video_id}")
def stream_video(video_id: int, db: Session = Depends(get_db)):
    """The file itself. FileResponse answers Range requests, which seeking needs."""
    video = db.get(Video, video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    path = Path(settings.video_dir) / video.file_path
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Video file not found")
    return FileResponse(path, media_type=MEDIA_TYPES.get(video.file_format, "video/mp4"))


@router.post("/api/scan")
def scan_videos(db: Session = Depends(get_db)):
    """Look for new videos now. Plain def: FastAPI runs it in a worker thread."""
    return {"status": "success", "stats": VideoScanner(db).scan_library()}
