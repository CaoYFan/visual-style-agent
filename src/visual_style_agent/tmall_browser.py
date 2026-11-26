"""Compatibility import for existing clients and stored tasks."""
import sys

from .platforms.tmall import browser

sys.modules[__name__] = browser
