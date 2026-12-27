"""Runtime configuration for the PDF extraction service."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-backed service limits and model options."""

    model_config = SettingsConfigDict(env_prefix="PDF_PARSER_", extra="ignore")

    max_upload_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    request_timeout_seconds: float = Field(default=600.0, gt=0)
    max_concurrent_inference: int = Field(default=2, ge=1)
    worker_count: int = Field(default=2, ge=1)
    max_page_count: int = Field(default=500, ge=1)
    max_page_pixels: int = Field(default=3000, ge=256)
    min_images_scale: float = Field(default=0.25, gt=0)
    images_scale: float = Field(default=2.0, gt=0)
    character_loss_threshold: float = Field(default=0.08, ge=0, le=1)
    minimum_ink_density: float = Field(default=0.03, ge=0, le=1)
    minimum_scan_characters: int = Field(default=40, ge=0)
    mojibake_ratio_threshold: float = Field(default=0.02, ge=0, le=1)
    vlm_endpoint: str | None = None
    vlm_api_key: str | None = None
    vlm_api_model: str | None = None
    vlm_engine: Literal["auto", "transformers", "vllm", "mlx", "api"] = "auto"
    vlm_timeout_seconds: float = Field(default=120.0, gt=0)
    vlm_concurrency: int = Field(default=1, ge=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
