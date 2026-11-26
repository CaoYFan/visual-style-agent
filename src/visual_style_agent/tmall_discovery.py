"""Compatibility import for existing clients and stored tasks."""
import sys

from .platforms.tmall import discovery

sys.modules[__name__] = discovery
