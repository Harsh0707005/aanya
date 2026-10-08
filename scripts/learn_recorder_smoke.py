"""Smoke test for the learn-mode recorder: record a few seconds, stop, report.

    python scripts/learn_recorder_smoke.py [seconds] [binary]

Prints the recorder's protocol lines, the bundle files and the first events.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

secs = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
binary = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.aanya/bin/aanya_learn_rec")
out = tempfile.mkdtemp(prefix="learn_smoke_")
p = subprocess.Popen([binary, "--out", out, "--fps", "2"], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
start = time.time()
first = p.stdout.readline().strip()
print("first:", first)
lines = [first]
while '"ready"' not in lines[-1] and '"error"' not in lines[-1] and time.time() - start < 20:
    lines.append(p.stdout.readline().strip())
    print("line:", lines[-1])
if '"error"' in lines[-1]:
    print("stderr:", p.stderr.read()[-500:])
    sys.exit(1)
time.sleep(secs)
p.stdin.write("stop\n")
p.stdin.flush()
rest, err = p.communicate(timeout=30)
print("after stop:", rest.strip())
for name in sorted(os.listdir(out)):
    print(f"  {name}: {os.path.getsize(os.path.join(out, name))} bytes")
with open(os.path.join(out, "events.jsonl")) as fh:
    for line in fh.readlines()[:8]:
        print("  event:", line.strip()[:200])
probe = shutil.which("ffprobe")
if probe and os.path.exists(os.path.join(out, "screen.mp4")):
    info = subprocess.run([probe, "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate",
                           "-show_entries", "format=duration", "-of", "json", os.path.join(out, "screen.mp4")],
                          capture_output=True, text=True).stdout
    print("ffprobe:", json.dumps(json.loads(info or "{}")))
print("bundle:", out)
