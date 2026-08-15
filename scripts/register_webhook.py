#!/usr/bin/env python3
"""Standalone entry point for registering the GitHub auto-deploy webhook."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator.webhook_register import main

if __name__ == "__main__":
    main()
