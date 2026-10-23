'use strict';

/**
 * Linux screen capture + image ops out of Electron's own APIs, in the shapes
 * lib/device-linux-media.js takes (`capture`, `imageOps`). No external
 * program is needed, so a downloaded AppImage has eyes on every desktop:
 *
 *   capture({interactive}) → {buf (PNG), width, height, screen:{width,height}, note}
 *       desktopCapturer.getSources: reads the screen on X11; on Wayland it goes
 *       through the xdg-desktop-portal (the system's share-screen dialog, once
 *       per app session). The thumbnail is requested at the display's physical
 *       size, so the image is the real screen, not a preview.
 *   imageOps.normalize / resize / crop  → nativeImage (PNG in, PNG out)
 *
 * Electron objects are handed in so this is testable with fakes.
 */

function createElectronEyes({ desktopCapturer, screen, nativeImage } = {}) {
  if (!desktopCapturer || !nativeImage) throw new Error('createElectronEyes needs desktopCapturer and nativeImage');

  function primaryPhysicalSize() {
    try {
      const d = screen.getPrimaryDisplay();
      const f = d.scaleFactor || 1;
      return { width: Math.round(d.size.width * f), height: Math.round(d.size.height * f) };
    } catch { return { width: 1920, height: 1080 }; }
  }

  async function capture({ interactive = false } = {}) {
    const size = primaryPhysicalSize();
    let sources;
    try {
      sources = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: size, fetchWindowIcons: false });
    } catch (err) {
      return { error: `error: screen capture failed: ${(err && err.message) || err}` };
    }
    const src = (sources || [])[0];
    if (!src || !src.thumbnail || src.thumbnail.isEmpty()) {
      return { error: 'error: screen capture produced no image (on Wayland, allow screen sharing for aanya in the system dialog).' };
    }
    const img = src.thumbnail;
    const { width, height } = img.getSize();
    return {
      buf: img.toPNG(), width, height, screen: size,
      note: interactive ? 'Drag-to-select is not available here; the full screen was captured. ' : '',
    };
  }

  const imageOps = {
    async normalize(buf) {
      const img = nativeImage.createFromBuffer(buf);
      if (img.isEmpty()) throw new Error('not an image');
      const { width, height } = img.getSize();
      const png = img.toPNG();
      return { buf: png, info: { kind: 'png', mime: 'image/png', width, height } };
    },
    async resize(buf, maxEdge) {
      const img = nativeImage.createFromBuffer(buf);
      if (img.isEmpty()) throw new Error('not an image');
      const { width, height } = img.getSize();
      const scale = maxEdge / Math.max(width, height);
      if (scale >= 1) return img.toPNG();
      return img.resize({ width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)), quality: 'good' }).toPNG();
    },
    async crop(buf, { x, y, w, h }) {
      const img = nativeImage.createFromBuffer(buf);
      if (img.isEmpty()) throw new Error('not an image');
      return img.crop({ x: Math.round(x), y: Math.round(y), width: Math.max(1, Math.round(w)), height: Math.max(1, Math.round(h)) }).toPNG();
    },
  };

  return { capture, imageOps };
}

module.exports = { createElectronEyes };
