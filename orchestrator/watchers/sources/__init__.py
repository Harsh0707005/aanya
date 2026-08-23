"""Watcher-type plugins. Each module here registers one watcher type via
@register_watcher_type on import (see base.load_watcher_sources()) — drop a
new file in to add a type, nothing else to wire up. `_`- and `test_`-prefixed
files are skipped, same convention as orchestrator/tools/__init__.py.
"""
