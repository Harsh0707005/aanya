"""Uses a chat in the installed app the way a person would, on an emulator:
open, send, get the answer, put the keyboard away, send again. Saves a picture
of every step and checks the message box is on screen each time."""
import re, subprocess, sys, time, pathlib

OUT = pathlib.Path('shots'); OUT.mkdir(exist_ok=True)
bad = []
n = 0

def adb(*a, raw=False):
    r = subprocess.run(['adb', *a], capture_output=True)
    return r.stdout if raw else r.stdout.decode(errors='replace')

W, H = map(int, re.findall(r'(\d+)x(\d+)', adb('shell', 'wm', 'size'))[-1])

def box():
    for _ in range(4):
        adb('shell', 'uiautomator', 'dump', '/sdcard/ui.xml')
        x = adb('shell', 'cat', '/sdcard/ui.xml')
        m = re.search(r'class="android.widget.EditText"[^>]*bounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"', x)
        if m: return tuple(map(int, m.groups())), x
        time.sleep(1)
    return None, x

def keyboard_top():
    """Where the keyboard starts on screen; the bottom of the screen when it is away."""
    d = adb('shell', 'dumpsys', 'window')
    for line in d.splitlines():
        if re.search(r'type=ime\b', line) and 'visible=true' in line:
            m = re.search(r'frame=\[\d+,(\d+)\]\[\d+,(\d+)\]', line)
            if m and H // 4 < int(m[1]) < int(m[2]): return int(m[1])
    return H

def where(label, xml=None):
    m = re.search(rf'(?:text|content-desc)="{re.escape(label)}"[^>]*bounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"', xml or box()[1])
    return tuple(map(int, m.groups())) if m else None

def look(name, check=True):
    global n
    n += 1
    (OUT / f'{n:02d}-{name}.png').write_bytes(adb('exec-out', 'screencap', '-p', raw=True))
    b, xml = box()
    (OUT / f'{n:02d}-{name}.xml').write_text(xml)
    kb = keyboard_top()
    ok = bool(b) and b[1] >= 0 and b[3] <= min(H, kb) + 2 and b[3] - b[1] > 40
    print(f'{name:28} box={b} keyboard_top={kb} screen={W}x{H} {"ok" if ok else "MISSING" if check else "-"}', flush=True)
    if check and not ok: bad.append(name)
    return b

def tap(b): adb('shell', 'input', 'tap', str((b[0] + b[2]) // 2), str((b[1] + b[3]) // 2))
def send(words, b):
    for _ in range(3):
        adb('shell', 'input', 'text', words.replace(' ', '%s')); time.sleep(2.5)
        go = where('Send')
        if go: return tap(go)
        tap(b); time.sleep(1)
    bad.append(f'could not type: {words}')

# A phone that has just started has no network for a while.
for _ in range(60):
    if 'ok' in adb('shell', 'curl -s -m 3 -o /dev/null http://10.0.2.2:8099/health && echo ok || (echo | nc -w 3 10.0.2.2 8099 && echo ok)'): break
    time.sleep(2)
else: print('no network on the emulator', flush=True)

adb('shell', 'am', 'start', '-W', '-a', 'android.intent.action.VIEW', '-d', 'aanya://chat/new', 'app.aanya.mobile')
time.sleep(14)
b = look('new-chat')
if b: tap(b); time.sleep(2)
for i, words in enumerate(['hello there', 'write a long plan', 'thanks']):
    b = look(f'{i}-before')
    if not b: break
    send(words, b); time.sleep(.7)
    look(f'{i}-sending')
    time.sleep(9)
    look(f'{i}-answered')
    adb('shell', 'input', 'keyevent', '4') if keyboard_top() < H else None
    time.sleep(1.5)
    b = look(f'{i}-keyboard-away')
    if b: tap(b); time.sleep(2)

# The + menu, with and without the keyboard: every choice has to be in full view.
def menu(name):
    b, _ = box()
    if not b: return
    plus = (int(W * .105), b[3] - 50)
    adb('shell', 'input', 'tap', *map(str, plus)); time.sleep(1.5)
    look(name)
    x = box()[1]
    for word in ('Photos', 'Files', 'Paste'):
        m = re.search(rf'(?:text|content-desc)="{word}"[^>]*bounds="\[\d+,(\d+)\]\[\d+,(\d+)\]"', x)
        ok = bool(m) and int(m[2]) - int(m[1]) > 30
        print(f'  {word}: {m.groups() if m else None} {"ok" if ok else "CUT OFF"}', flush=True)
        if not ok: bad.append(f'{name}/{word}')
    adb('shell', 'input', 'tap', *map(str, plus)); time.sleep(1)
menu('menu-with-keyboard')
adb('shell', 'input', 'keyevent', '4') if keyboard_top() < H else None
time.sleep(1.5)
menu('menu')

# An older chat with a lot in it: the case people reported losing the box in.
adb('shell', 'am', 'start', '-W', '-a', 'android.intent.action.VIEW', '-d', "'aanya://chat/old?title=Finding%20emails%20in%20archive'", 'app.aanya.mobile'); time.sleep(6)
b = look('old-chat')
def away():
    if keyboard_top() < H: adb('shell', 'input', 'keyevent', '4'); time.sleep(1.5)
def home():
    adb('shell', 'input', 'keyevent', '3'); time.sleep(7)
    adb('shell', 'am', 'start', '-W', '-n', 'app.aanya.mobile/.MainActivity'); time.sleep(3)
for name, words, then in (('long', 'another long one', None), ('keyboard-away-early', 'a long one please', away), ('left-the-app', 'one more long one', home), ('late-result', 'tell me later', None), ('late-result-away', 'tell me later again', away)):
    if not b: break
    tap(b); time.sleep(2)
    b, _ = box()
    if not b: bad.append(f'old-{name}: box gone on focus'); look(f'old-{name}-focus'); break
    send(words, b)
    if then: then()
    time.sleep(12)
    b = look(f'old-{name}')
for _ in range(3): adb('shell', 'input', 'swipe', '500', '700', '500', '1250', '150')
time.sleep(1); look('old-scrolled-up')
away(); look('old-keyboard-away')

adb('shell', 'input', 'keyevent', '3'); time.sleep(2)
adb('shell', 'am', 'start', '-W', '-n', 'app.aanya.mobile/.MainActivity'); time.sleep(3)
look('back-from-home')

# First launch with no connection: the sign-in page has to be readable, with
# the phone's animations on and off.
for scale in ('1', '0', '0', '0'):
    for k in ('window_animation_scale', 'transition_animation_scale', 'animator_duration_scale'): adb('shell', 'settings', 'put', 'global', k, scale)
    adb('shell', 'pm', 'clear', 'app.aanya.mobile')
    adb('shell', 'cmd', 'connectivity', 'airplane-mode', 'enable'); time.sleep(2)
    adb('shell', 'am', 'start', '-W', '-n', 'app.aanya.mobile/.MainActivity'); time.sleep(16)
    name = f'sign-in-animations-{"on" if scale == "1" else "off"}'
    look(name, check=False)
    ok = bool(where('Sign in'))
    print(f'  sign-in page: {"ok" if ok else "BLANK"}', flush=True)
    if not ok: bad.append(name)
    adb('shell', 'cmd', 'connectivity', 'airplane-mode', 'disable')
print('problems:', bad)
print('crashes:', adb('logcat', '-d', '-b', 'crash')[-3000:])
sys.exit(1 if bad else 0)
