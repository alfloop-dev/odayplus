#!/usr/bin/env python3
"""Compatibility CLI and module entrypoint for the canonical release manifest module.

The canonical implementation lives in ``product_ops/deployment/release_manifest.py``.
Importing this module aliases the canonical module object so public exports,
private helpers, and test monkeypatches share one module namespace; running it
as a script invokes the same ``main`` entrypoint.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import product_ops.deployment.release_manifest as _canonical  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_canonical.main())

__all__ = _canonical.__all__
sys.modules[__name__] = _canonical
