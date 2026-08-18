"""Helper package for `orchestrator/tools/teams_local.py` — pure-Python
readers for LevelDB (LOG/SSTable), raw-block Snappy, and Chromium's
IndexedDB/V8-ValueSerializer encodings.

Leading-underscore package name so this project's tool auto-discovery
(`orchestrator/tools/__init__.py`) skips it when scanning for standalone
tools — these are helper modules, not tools themselves.
"""
