"""Learn mode: teach aanya by demonstration.

The desktop records the screen, the user's spoken narration and a timestamped
event log (app/window/URL changes, clicks with the UI element under the
pointer, typed text with secure fields redacted). The bundle is uploaded to the
brain, which turns it into durable knowledge in the stores the normal pipeline
already reads: site maps (site_memory), app notes (app_memory), guided
workflows and a memory fact. See docs/learn_mode.md.

Modules:
  privacy   - the event-log privacy filter (also enforced on the Mac)
  timeline  - events + narration merged into one timeline; keyframe selection
  extract   - the vision-model calls that turn the timeline into knowledge
  persist   - writes that knowledge into the existing stores
  store     - the learn_sessions table
  process   - the background pipeline for one uploaded session
  api       - /learn/sessions routes
"""
