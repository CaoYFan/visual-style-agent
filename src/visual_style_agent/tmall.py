"""Compatibility import for existing clients and stored tasks."""
import sys

from .platforms.tmall import adapter

sys.modules[__name__] = adapter
