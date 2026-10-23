# aanya on Linux

The Linux build is one file: `aanya-desktop-<version>-x86_64.AppImage`. It
runs on any x86_64 distribution (Ubuntu 20.04+, Debian 11+, Fedora 32+, Arch,
openSUSE…) because the whole app — Electron, Chromium, Node, the browser
bridge — is inside the file. Nothing is installed system-wide.

```sh
chmod +x aanya-desktop-*.AppImage
./aanya-desktop-*.AppImage
```

If it says something like `dlopen(): error loading libfuse.so.2`, either
install `libfuse2` (`sudo apt install libfuse2`, `sudo dnf install fuse-libs`)
or run it without FUSE: `./aanya-desktop-*.AppImage --appimage-extract-and-run`.

Updates: the app checks `latest-linux.json`, downloads the new AppImage,
verifies its sha256 and, on **Restart & install**, replaces the file it is
running from and restarts. (If you run from an extracted folder instead of the
AppImage, it tells you where the download is instead.)

## What works, by desktop

| | X11 session | Wayland session |
|---|---|---|
| Chat, voice-less notch-less app, sign-in, updates | yes | yes |
| `run_shell` / `terminal` (`/bin/sh`) | yes | yes |
| Browser automation (aanya's own Chrome/Chromium profile) | yes | yes |
| Coding agents (cursor-agent / claude on the PATH) | yes | yes |
| Screenshots / reading images (Electron captures the screen itself) | yes | yes, via the system's share-screen dialog |
| `desktop_control`: click / type / keys / scroll / windows / launch apps (xdotool) | yes, with `xdotool` installed | no (not advertised) |
| `find_text` / `click_text` (OCR) | with `tesseract-ocr` | no |
| `read_ui_tree` / `find_element` / `click_element` | no — Linux has no universal accessibility tree; aanya says so and uses OCR or vision | no |
| Teach aanya: screen + microphone recording | yes | yes (share-screen dialog once) |
| Teach aanya: clicks, typed text, app/window changes in the event log | yes, with `xinput` + `xprop` (packages `xinput`, `x11-utils`) | no — narrate what you do; the video and your voice carry the lesson |
| Voice mode, the notch, screen-context card | not on Linux (by design, for now) | |

Optional packages that unlock more (`sudo apt install …` / your distro's equivalent):

- `xdotool` — desktop control on X11 (click, type, keyboard shortcuts, window focus)
- `wmctrl` — nicer window/app listing (xdotool + xprop are the fallback)
- `tesseract-ocr` — `find_text` / `click_text`
- `xinput x11-utils` — teach-mode event log (clicks and typing) on X11
- `ffmpeg` — video frames in `view_image`; a seekable header on teach-mode recordings
- a Chromium-family browser — Google Chrome, Chromium, Brave, Edge or Vivaldi (`AANYA_BROWSER_APP=<command>` to pick one)

Without any of them, chat, shell, browser automation and screenshots still work.

## How the pieces are implemented

- **Shell**: `/bin/sh -c`, detached process group, same as macOS (`lib/device-bridge.js`).
  `childEnv` adds `~/.local/bin`, `~/.npm-global/bin`, `/snap/bin` and the
  Flatpak export dir so a desktop-launched app finds per-user CLIs.
- **Eyes** (`lib/device-linux-media.js`): screenshots from Electron's
  `desktopCapturer` at the display's physical size (`lib/linux/electron-eyes.js`),
  image decode/resize/crop from `nativeImage`; when those are not handed in
  (tests) the desktop's own tools are tried (`grim`, `gnome-screenshot`,
  `spectacle`, `scrot`, `maim`, ImageMagick) — `lib/linux/screen.js`.
  `meta.screen` carries the display size so the brain can turn a
  vision-located fraction into `click_at` pixels, exactly as on Windows.
- **Hands** (`lib/device-linux-desktop.js`): the same 22 `desktop_control`
  actions as macOS/Windows. Input through `xdotool`; windows through `wmctrl`
  (else `xdotool search` + `xprop`); `launch_app` picks the matching
  `.desktop` entry and starts it with `gio launch`; OCR through `tesseract`;
  `look_at_*` / `click_where_vision_says` ship the screenshot and the brain
  does the looking. Dangerous shortcuts (`alt+f4`, `super+l`, `ctrl+alt+delete`…)
  need `confirm=true`. Advertised only on X11 with xdotool present.
- **Teach aanya** (`lib/linux/learn-recorder.js`): a hidden window records the
  screen (`getDisplayMedia`, ~2 fps, ≤1440 px) with the microphone into
  `screen.webm`; `lib/linux/x11-event-log.js` writes the same `events.jsonl`
  the Mac recorder writes (app/window/url/click/typed/key/shortcut) from
  `xprop -spy` and `xinput test-xi2`. Text typed into a window whose title
  looks like a sign-in is redacted on the device; the brain redacts again.
  The brain pipeline (`orchestrator/learn/`) is unchanged — ffmpeg reads the
  webm as it reads the Mac's mp4.
- **Browser** (`lib/device-browser.js`): Chrome/Chromium is started directly
  with `--remote-debugging-port` on its own profile (`~/.aanya/chrome-profile`);
  the Playwright MCP bridge runs on Electron's bundled Node, so Node need not
  be installed.
- **Updater** (`lib/updater.js`): per-platform manifest (`latest-linux.json`,
  key `appimage_url`); verified download → **Restart & install** copies the
  file beside the running AppImage (`$APPIMAGE`), `chmod +x`, renames it over,
  and starts the new one.
- **Deep links** (`aanya://…`): the `.desktop` entry registers the scheme;
  a second launch with the URL reaches the running app through
  `second-instance`.

## Smoke test on a real Linux desktop

Run through this on an X11 session and, separately, a Wayland session.

1. `chmod +x` the AppImage and start it. The window appears; sign in; the
   setup walkthrough runs. Settings shows no voice toggle (expected).
2. In chat: "how many files are on my desktop" → runs on this computer via
   `run_shell` (Live tab shows "Ran a command on your computer").
3. "take a screenshot and tell me what's on screen" → a screenshot arrives at
   the brain. On Wayland the system's share-screen dialog appears once.
4. "open example.com in your browser and tell me the heading" → aanya's own
   Chrome/Chromium starts on its profile; the heading is read.
5. X11 + xdotool: "open the text editor, type hello and save it" →
   `launch_app`, `type_text`, `key_combo ctrl+s`. Check the file.
6. X11 + tesseract: "click the word Save on screen" → `click_text`.
7. Teach aanya → pick a topic → Start. A red recording pill appears
   top-centre; demonstrate something in another app while narrating; Stop.
   The session processes and shows up as learned. On X11 with xinput, the
   session's steps include your clicks; on Wayland, the narrated steps.
8. Settings → Check for updates: "You're up to date" (reads `latest-linux.json`).
9. Quit and relaunch: still signed in, chats present.

Report what fails with the Live tab (Developer mode on) and
`~/.config/aanya/` logs.
