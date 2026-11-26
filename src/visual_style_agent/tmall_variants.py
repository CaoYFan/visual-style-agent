"""Compatibility import for existing clients and stored tasks."""
import sys

from .platforms.tmall import variants

sys.modules[__name__] = variants
