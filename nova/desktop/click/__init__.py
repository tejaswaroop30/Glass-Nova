"""nova.desktop.click - Physical clicking and coordinate mapping utilities."""
from .coordinate import (
    ensure_dpi_awareness,
    get_screen_metrics,
    normalized_to_screen_coords,
    image_pixels_to_screen_coords,
    get_active_window_title,
)

__all__ = [
    "ensure_dpi_awareness",
    "get_screen_metrics",
    "normalized_to_screen_coords",
    "image_pixels_to_screen_coords",
    "get_active_window_title",
]