'use strict';
/**
 * electron-builder afterSign hook: re-sign the .app with aanya's own signing
 * certificate, before the DMG is made.
 *
 * Why: an ad-hoc signature (identity "-") is a fingerprint of that exact
 * build, so every update looks like a different app to macOS, and the
 * keychain stops letting it read the key that protects the saved sign-in:
 * people were asked to sign in again after each update. Signed with one
 * certificate, the designated requirement becomes
 *   identifier "app.aanya.desktop" and certificate root = H"<cert>"
 * which is the same for every release, so "Always Allow" sticks.
 *
 * The certificate is self-made (not Apple's), so this changes nothing about
 * Gatekeeper; it only gives the app a stable identity. macOS's codesign
 * won't use an untrusted certificate, so this uses rcodesign, which signs
 * straight from the .p12.
 *
 * Runs only when the release workflow provides AANYA_SIGN_P12,
 * AANYA_SIGN_P12_PASSWORD_FILE and RCODESIGN; a local build stays ad-hoc.
 */
const { execFileSync } = require('child_process');
const path = require('path');

exports.default = async function afterSign(context) {
  if (context.electronPlatformName !== 'darwin') return;
  const p12 = process.env.AANYA_SIGN_P12;
  const pass = process.env.AANYA_SIGN_P12_PASSWORD_FILE;
  const tool = process.env.RCODESIGN;
  if (!p12 || !pass || !tool) {
    console.log('[after-sign] no signing certificate configured; keeping the ad-hoc signature');
    return;
  }
  const app = path.join(context.appOutDir, `${context.packager.appInfo.productFilename}.app`);
  console.log(`[after-sign] signing ${app} with aanya's certificate`);
  execFileSync(tool, ['sign', '--p12-file', p12, '--p12-password-file', pass, app], { stdio: 'inherit' });
  execFileSync('codesign', ['--verify', '--deep', '--strict', app], { stdio: 'inherit' });
  const req = execFileSync('codesign', ['-d', '-r-', app], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })
    .toString();
  console.log(`[after-sign] ${req.trim()}`);
  if (!/certificate root = H"/.test(req)) {
    throw new Error('[after-sign] the app is not signed with the certificate; refusing to package it');
  }
};
