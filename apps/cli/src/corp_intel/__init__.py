"""ACIA command-line interface package.

Bootstraps the repository's ``scripts`` and local web backend paths so the
CLI can be run via ``python -m corp_intel`` or the ``apps/cli/corp-intel``
wrapper without installing packages.
"""
from __future__ import annotations

import sys
from pathlib import Path

__version__ = "0.5.0"

PROJECT_ROOT = Path(__file__).resolve().parents[4]
for _extra in (PROJECT_ROOT / "scripts", PROJECT_ROOT / "apps" / "web" / "backend"):
    _text = str(_extra)
    if _text not in sys.path:
        sys.path.insert(0, _text)
