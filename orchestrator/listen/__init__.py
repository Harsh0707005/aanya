"""Listening: aanya hears a meeting or any conversation on the person's
computer while they have it switched on, and remembers what was said.

The desktop app records the microphone and the computer's own sound as two
tracks, cuts them into pieces about a minute long and uploads each piece as it
is made (listen/api.py). Each piece is transcribed when it arrives
(listen/process.py), so the conversation can be asked about while it is still
going. When listening stops, the pieces become one transcript, notes are
written (summary, decisions, action items), the whole thing is saved to the
knowledge corpus so later chats recall it, and the audio is kept in the
person's own folder on the server.

See docs/listening.md.
"""
