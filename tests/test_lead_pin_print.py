"""Synthetic selectable-text PDF pages, independent of installed CAD and CJK fonts."""
import hashlib
import json

import pytest

from cadmcp.pdf_delivery import MM_PER_POINT
