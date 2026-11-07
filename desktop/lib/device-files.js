'use strict';

/**
 * fetch_file / save_file — move files between this computer and the person's
 * workspace on the aanya server, over the device link.
 *
 * aanya's coding agents and file tools run on the server, inside the
 * person's own workspace folder there. When they ask for something that
 * lives only on this machine ("the PDF on my desktop"), the brain calls
 * fetch_file; when a finished file should land on this disk, save_file.
 *
 *   fetch_file {path, inline_limit?, max_bytes?}
 *       -> small file:  payload {text, name, size, b64}
 *       -> large file:  uploads through the app's own authenticated
 *                       POST /upload and returns {text, name, size, upload_id}
 *   save_file  {file_id, filename, destination?}
 *       -> downloads GET /files/<id> with the session token and writes it
 *          (default ~/Downloads/<filename>; never overwrites: -2, -3, …)
 *       -> payload {text, saved_path}
 *
 * Handlers return `{ ok: true, payload }` / `{ ok: false, error }` and never
 * throw. Only a path the brain named is ever read; nothing is logged.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const DEFAULT_INLINE_LIMIT = 8 * 1024 * 1024;
const DEFAULT_MAX_BYTES = 200 * 1024 * 1024;

function expandHome(p, homedir) {
  const s = String(p || '').trim();
  if (!s) return '';
  if (s === '~') return homedir;
  if (s.startsWith('~/') || s.startsWith('~\\')) return path.join(homedir, s.slice(2));
  return s;
}

function uniquePath(dir, filename, existsSync) {
  const base = path.basename(filename || 'file') || 'file';
  let candidate = path.join(dir, base);
  if (!existsSync(candidate)) return candidate;
  const ext = path.extname(base);
  const stem = base.slice(0, base.length - ext.length);
  for (let n = 2; n < 1000; n += 1) {
    candidate = path.join(dir, `${stem}-${n}${ext}`);
    if (!existsSync(candidate)) return candidate;
  }
  return path.join(dir, `${stem}-${Date.now()}${ext}`);
}

/**
 * @param {{
 *   getServerUrl?: () => string,
 *   getToken?: () => string,
 *   fetchImpl?: typeof fetch,
 *   fsImpl?: typeof fs,
 *   homedir?: string,
 * }} opts
 */
function createFileTools(opts = {}) {
  const fsx = opts.fsImpl || fs;
  const homedir = opts.homedir || os.homedir();
  const fetchImpl = opts.fetchImpl || globalThis.fetch;
  const getServerUrl = typeof opts.getServerUrl === 'function' ? opts.getServerUrl : () => '';
  const getToken = typeof opts.getToken === 'function' ? opts.getToken : () => '';

  function serverBase() {
    const base = String(getServerUrl() || '').replace(/\/+$/, '');
    if (!base) throw new Error('the app has no server address configured');
    return base;
  }

  async function uploadToServer(buf, name) {
    const token = String(getToken() || '');
    if (!token) throw new Error('the app is not signed in');
    const form = new FormData();
    form.append('file', new Blob([buf]), name);
    const res = await fetchImpl(`${serverBase()}/upload`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}` },
      body: form,
    });
    if (!res.ok) throw new Error(`upload failed (HTTP ${res.status})`);
    const meta = await res.json();
    if (!meta || !meta.id) throw new Error('upload returned no file id');
    return meta.id;
  }

  async function fetch_file(args = {}) {
    try {
      const target = expandHome(args.path, homedir);
      if (!target) return { ok: false, error: "error: 'path' is required" };
      let st;
      try { st = await fsx.promises.stat(target); } catch {
        return { ok: false, error: `error: no such file on this computer: ${args.path}` };
      }
      if (!st.isFile()) return { ok: false, error: `error: not a file: ${args.path}` };
      const maxBytes = Number(args.max_bytes) > 0 ? Number(args.max_bytes) : DEFAULT_MAX_BYTES;
      if (st.size > maxBytes) {
        return { ok: false, error: `error: ${path.basename(target)} is ${(st.size / 1048576).toFixed(0)} MB, above the ${(maxBytes / 1048576).toFixed(0)} MB limit` };
      }
      const buf = await fsx.promises.readFile(target);
      const name = path.basename(target);
      const inlineLimit = Number(args.inline_limit) > 0 ? Number(args.inline_limit) : DEFAULT_INLINE_LIMIT;
      if (buf.length <= inlineLimit) {
        return { ok: true, payload: { text: `read ${name} (${buf.length} bytes)`, name, size: buf.length, b64: buf.toString('base64') } };
      }
      const uploadId = await uploadToServer(buf, name);
      return { ok: true, payload: { text: `uploaded ${name} (${buf.length} bytes)`, name, size: buf.length, upload_id: uploadId } };
    } catch (err) {
      return { ok: false, error: `error: ${(err && err.message) || String(err)}` };
    }
  }

  async function save_file(args = {}) {
    try {
      const fileId = String(args.file_id || '').trim();
      if (!/^[0-9a-f]{32}$/.test(fileId)) return { ok: false, error: "error: 'file_id' is required" };
      const filename = path.basename(String(args.filename || 'file')) || 'file';
      const token = String(getToken() || '');
      if (!token) return { ok: false, error: 'error: the app is not signed in' };
      const destRaw = expandHome(args.destination, homedir);
      let dest;
      if (!destRaw) {
        dest = uniquePath(path.join(homedir, 'Downloads'), filename, fsx.existsSync);
      } else {
        let isDir = false;
        try { isDir = (await fsx.promises.stat(destRaw)).isDirectory(); } catch { isDir = !path.extname(destRaw); }
        dest = isDir ? uniquePath(destRaw, filename, fsx.existsSync)
          : (fsx.existsSync(destRaw) ? uniquePath(path.dirname(destRaw), path.basename(destRaw), fsx.existsSync) : destRaw);
      }
      const res = await fetchImpl(`${serverBase()}/files/${fileId}`, { headers: { Authorization: `Bearer ${token}` } });
      if (!res.ok) return { ok: false, error: `error: download failed (HTTP ${res.status})` };
      const buf = Buffer.from(await res.arrayBuffer());
      await fsx.promises.mkdir(path.dirname(dest), { recursive: true });
      await fsx.promises.writeFile(dest, buf);
      return { ok: true, payload: { text: `saved ${filename} to ${dest}`, saved_path: dest, size: buf.length } };
    } catch (err) {
      return { ok: false, error: `error: ${(err && err.message) || String(err)}` };
    }
  }

  return { fetch_file, save_file };
}

module.exports = { createFileTools, expandHome, uniquePath, DEFAULT_INLINE_LIMIT, DEFAULT_MAX_BYTES };
