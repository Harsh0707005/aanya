"""Bring memory over from another assistant (ChatGPT, Claude, anything else).

  store.py    memory_imports rows + which memory came from which import
  parse.py    read an export file into plain documents
  prompts.py  the prompt a person pastes into another assistant, and the
              extraction prompt used here
  process.py  the background job: read, extract, save
  api.py      /memory/imports routes

docs/memory_import.md describes the whole flow.
"""
