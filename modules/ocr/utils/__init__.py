"""Utility modules for OCR processing."""

from .garbage_detection import is_garbage_text
from .paddle_vl_pixels import get_min_pixels, image_pixel_budget

__all__ = ['is_garbage_text', 'get_min_pixels', 'image_pixel_budget']
