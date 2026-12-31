"""Video model."""

from sqlalchemy import Column, Integer, String, DateTime, Float
from datetime import datetime
from ..database import Base


class Video(Base):
    """One video file under video_dir."""

    __tablename__ = "videos"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    show = Column(String, nullable=False, default="")  # folder name, "" for loose files

    file_path = Column(String, nullable=False, unique=True)  # relative to video_dir
    file_format = Column(String, nullable=True)
    file_mtime = Column(Float, nullable=True)  # re-probe only when this changes
    duration = Column(Float, nullable=True)  # seconds
    poster_path = Column(String, nullable=True)  # /static/covers/...

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<Video(id={self.id}, title='{self.title}')>"
