"""Compatibility import for existing clients and stored tasks."""
import sys

from .platforms.tmall import session

sys.modules[__name__] = session
