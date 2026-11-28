"""VANTYX Video Production & Rendering Schemas."""

from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field


class RenderSettingsInput(BaseModel):
    """Configuration options for vertical video rendering."""
    layout_style: str = Field(
        default="blurred_backdrop",
        description="blurred_backdrop | crop_center | crop_shooter",
    )
    crop_x_offset_pct: float = Field(
        default=0.5,
        description="Horizontal framing offset percentage for shooter/gameplay crop (0.0=left, 0.5=center, 1.0=right)",
    )
    has_burned_subtitles: bool = Field(
        default=True,
        description="Whether to render subtitle text overlay onto the vertical canvas",
    )
    resolution: str = Field(
        default="1440x2560",
        description="Target video resolution (720x1280 | 1080x1920 | 1440x2560 | 2160x3840)",
    )
    encoder: str = Field(
        default="libx264",
        description="Video encoder (libx264 | h264_nvenc)",
    )
    preset: str = Field(
        default="slow",
        description="Encoding preset (slow | medium | fast)",
    )
    crf: int = Field(
        default=17,
        description="Constant Rate Factor (17 = visual lossless HD default)",
    )
    normalize_audio: bool = Field(default=True, description="Apply EBU R128 loudness normalization")


class RenderJobBase(BaseModel):
    candidate_id: int
    source_id: int
    resolution: str = "1440x2560"
    format_aspect: str = "9:16"
    layout_style: str = "blurred_backdrop"
    has_burned_subtitles: bool = True
    is_synthetic: bool = False


class RenderJobCreate(RenderJobBase):
    pass


class RenderJobResponse(RenderJobBase):
    id: int
    status: str  # queued | rendering | completed | failed
    progress_pct: float
    output_file_path: Optional[str] = None
    thumbnail_path: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
