'use strict';

/**
 * electron-builder custom Windows sign hook — SSL.com eSigner via CodeSignTool.
 *
 * Wired as `win.signtoolOptions.sign` in package.json, so electron-builder
 * calls it for EVERY file it would normally hand to signtool: the app's exe
 * inside the package and the NSIS installer. Signing both is what makes the
 * whole install signed (SmartScreen and Smart App Control look at the exe that
 * runs, not just the setup file).
 *
 * Why this route: Artifact Signing (Microsoft's service) is unavailable to
 * individuals/organizations outside its regions (India included), and since
 * 2023 an OV certificate's key must live on hardware, so a .pfx in CI is not
 * an option. eSigner keeps the OV key in SSL.com's HSM and signs from CI with
 * their CodeSignTool CLI, using a TOTP secret as the second factor.
 *
 * Behaviour:
 *   - No ESIGNER_* secrets → logs once and returns: the build stays UNSIGNED
 *     (the workflow then reports it as such). Never throws for "not
 *     configured".
 *   - Secrets present → runs
 *       CodeSignTool.bat sign -username=… -password=… -totp_secret=…
 *         [-credential_id=…] -input_file_path=<file> -output_dir_path=<tmp>
 *     and moves the signed output over the original. Signing to a temp dir
 *     (not in place) is deliberate: CodeSignTool PROMPTS before overwriting an
 *     input file, which would hang CI.
 *   - A real signing failure throws, so electron-builder fails the build —
 *     never a build that claims to be signed and isn't. Secrets are redacted
 *     from anything logged.
 *
 * Env: ESIGNER_USERNAME, ESIGNER_PASSWORD, ESIGNER_TOTP_SECRET (required),
 *      ESIGNER_CREDENTIAL_ID (only if the account holds several certificates),
 *      CODE_SIGN_TOOL_PATH (directory containing CodeSignTool.bat; the release
 *      workflow downloads the tool and sets this).
 *
 * Exact CLI contract from SSL.com's CodeSignTool command guide: flags use
 * `-name=value` (no space); the Windows download bundles its own Java.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn } = require('child_process');

const REQUIRED = Object.freeze(['ESIGNER_USERNAME', 'ESIGNER_PASSWORD', 'ESIGNER_TOTP_SECRET']);
const BAT_NAME = 'CodeSignTool.bat';
const TIMEOUT_MS = 10 * 60 * 1000;

function shouldSign(env = process.env) {
  return REQUIRED.every((k) => String(env[k] || '').trim().length > 0);
}

/** Directory that holds CodeSignTool.bat, from CODE_SIGN_TOOL_PATH (dir or the .bat itself). */
function toolDir(env = process.env) {
  const raw = String(env.CODE_SIGN_TOOL_PATH || '').trim();
  if (!raw) return null;
  // win32.dirname understands both separators; posix dirname would treat
  // "C:\cst\CodeSignTool.bat" as a bare filename.
  return raw.toLowerCase().endsWith('.bat') ? path.win32.dirname(raw) : raw;
}

/** The exact CodeSignTool argv (after the .bat), per SSL.com's command guide. */
function buildArgs({ username, password, totpSecret, credentialId, inputPath, outputDir }) {
  const args = ['sign', `-username=${username}`, `-password=${password}`, `-totp_secret=${totpSecret}`];
  if (credentialId) args.push(`-credential_id=${credentialId}`);
  args.push(`-input_file_path=${inputPath}`, `-output_dir_path=${outputDir}`);
  return args;
}

/** Strip the secrets out of tool output before it reaches a log. */
function redact(text, env) {
  let out = String(text || '');
  for (const k of ['ESIGNER_PASSWORD', 'ESIGNER_TOTP_SECRET', 'ESIGNER_USERNAME']) {
    const v = String(env[k] || '');
    if (v.length >= 3) out = out.split(v).join('***');
  }
  return out;
}

/**
 * Sign one file in place (via a temp output dir + move). Every seam is
 * injectable so the test never runs the real tool.
 */
async function signFile(filePath, {
  env = process.env, spawn = defaultSpawn, log = (m) => console.log(m), fsImpl = fs, tmpdir = os.tmpdir(), comspec,
} = {}) {
  const dir = toolDir(env);
  if (!dir) throw new Error('[win-sign] CODE_SIGN_TOOL_PATH is not set (directory containing CodeSignTool.bat)');
  const bat = path.join(dir, BAT_NAME);
  if (!fsImpl.existsSync(bat)) throw new Error(`[win-sign] ${BAT_NAME} not found at ${bat}`);
  if (!fsImpl.existsSync(filePath)) throw new Error(`[win-sign] file to sign does not exist: ${filePath}`);

  const outDir = fsImpl.mkdtempSync(path.join(tmpdir, 'aanya-sign-'));
  const args = buildArgs({
    username: env.ESIGNER_USERNAME, password: env.ESIGNER_PASSWORD, totpSecret: env.ESIGNER_TOTP_SECRET,
    credentialId: String(env.ESIGNER_CREDENTIAL_ID || '').trim() || null,
    inputPath: filePath, outputDir: outDir,
  });
  log(`[win-sign] eSigner: signing ${path.basename(filePath)}`);

  // A .bat needs cmd.exe in front (recent Node refuses to spawn .bat/.cmd
  // directly); Node quotes each argv element, so the secrets never go through
  // a shell string we assembled ourselves.
  const shell = comspec || env.ComSpec || env.COMSPEC || 'cmd.exe';
  await new Promise((resolve, reject) => {
    let out = '';
    let child;
    try {
      child = spawn(shell, ['/d', '/s', '/c', bat, ...args], { cwd: dir, env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch (err) {
      reject(new Error(`[win-sign] could not start CodeSignTool: ${err.message}`));
      return;
    }
    const timer = setTimeout(() => { try { child.kill(); } catch { /* ignore */ } reject(new Error('[win-sign] CodeSignTool timed out')); }, TIMEOUT_MS);
    if (child.stdout) child.stdout.on('data', (d) => { out += String(d); });
    if (child.stderr) child.stderr.on('data', (d) => { out += String(d); });
    child.on('error', (err) => { clearTimeout(timer); reject(new Error(`[win-sign] CodeSignTool failed to run: ${err.message}`)); });
    child.on('close', (code) => {
      clearTimeout(timer);
      // CodeSignTool can exit 0 and still report an error in its output.
      const text = redact(out, env);
      if (code !== 0 || /\berror\b/i.test(text) && !/signed successfully|Code signed successfully/i.test(text)) {
        reject(new Error(`[win-sign] CodeSignTool exited ${code}:\n${text.trim().slice(-2000)}`));
        return;
      }
      resolve();
    });
  });

  const signed = path.join(outDir, path.basename(filePath));
  if (!fsImpl.existsSync(signed)) {
    throw new Error(`[win-sign] CodeSignTool produced no output file at ${signed}`);
  }
  fsImpl.copyFileSync(signed, filePath);
  try { fsImpl.rmSync(outDir, { recursive: true, force: true }); } catch { /* ignore */ }
  log(`[win-sign] signed ${path.basename(filePath)}`);
}

let warnedUnsigned = false;

/** electron-builder entry point: (configuration, packager) → Promise. */
async function sign(configuration /* , packager */) {
  const env = process.env;
  if (!shouldSign(env)) {
    if (!warnedUnsigned) {
      warnedUnsigned = true;
      console.log('[win-sign] eSigner secrets (ESIGNER_USERNAME/PASSWORD/TOTP_SECRET) not set — leaving the build UNSIGNED');
    }
    return;
  }
  const filePath = configuration && configuration.path;
  if (!filePath) throw new Error('[win-sign] electron-builder passed no file path to sign');
  await signFile(filePath, { env });
}

module.exports = sign;
module.exports.default = sign;
module.exports.shouldSign = shouldSign;
module.exports.buildArgs = buildArgs;
module.exports.signFile = signFile;
module.exports.toolDir = toolDir;
module.exports.redact = redact;
module.exports.REQUIRED = REQUIRED;
module.exports.BAT_NAME = BAT_NAME;
