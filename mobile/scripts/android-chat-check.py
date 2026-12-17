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
    d = adb('shell', 'dumpsys', 'window', 'InputMethod')
    if 'mInputShown=true' not in adb('shell', 'dumpsys', 'input_method'): return H
    t = [int(y) for y in re.findall(r'(?:touchable region|mGivenContentInsets|contentInsets)=?.*?\[\d+,(\d+)\]', d) if int(y) > H // 4]
    return min(t) if t else H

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
    adb('shell', 'input', 'text', words.replace(' ', '%s')); time.sleep(1.5)
    b, _ = box()
    # the send button sits at the right end of the box's last line
    adb('shell', 'input', 'tap', str(W - int(W * .075)), str(b[3] - 50)) if b else None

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
adb('shell', 'input', 'keyevent', '3'); time.sleep(2)
adb('shell', 'am', 'start', '-W', '-n', 'app.aanya.mobile/.MainActivity'); time.sleep(3)
look('back-from-home')
print('crashes:', adb('logcat', '-d', '-b', 'crash')[-3000:])
sys.exit(1 if bad else 0)
