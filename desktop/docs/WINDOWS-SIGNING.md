# Windows code signing for the aanya desktop app

The release workflow (`.github/workflows/desktop-release.yml`, job
`build-and-upload-windows`) signs the Windows installer **and** the app's exe
when signing secrets are present, and ships an unsigned build when they are
not — exactly like the macOS job's `MAC_SIGN_*` gating. Nothing is signed
until you provision a certificate; this document is how, and what signing
does and does not buy.

---

## First, the honest SmartScreen picture (read this before paying for anything)

Microsoft's current guidance
([SmartScreen reputation for Windows app developers](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation),
updated 2026):

| How the app is signed | First-download SmartScreen behaviour |
|---|---|
| **Microsoft Store** | ✅ **No warning, ever** — Microsoft re-signs Store apps |
| Valid certificate (OV **or EV**, incl. Artifact Signing) | ⚠️ Warning *until reputation accumulates*; your verified **publisher name is shown** |
| Unsigned | ⚠️ "Windows protected your PC"; enterprise policy can block entirely |
| Self-signed | ⚠️ Same as unsigned |

Two things that used to be true and **no longer are**:

- *"EV = instant trust"* — Microsoft: "EV certificates no longer bypass
  SmartScreen … Paying a premium for EV solely to avoid SmartScreen warnings is
  no longer justified."
- *"A cert makes the warning go away"* — reputation is earned by **clean
  install volume** ("several weeks and hundreds of clean installs from a wide
  audience"). There is no manual review for consumer endpoints.

So why sign at all? Because it is **necessary, even if not sufficient**:

1. The dialog shows **your publisher name** instead of "Unknown publisher".
2. Reputation **carries across versions** when every release is signed with the
   same identity; unsigned builds restart from zero on every update.
3. **Windows 11 Smart App Control blocks unsigned executables outright** (not a
   warning you can click through) — unsigned is becoming "won't run" for many
   users.

**The only path to zero warnings is the Microsoft Store.** Plan for a Store
listing (Microsoft re-signs; the same installer logic can produce an MSIX via
electron-builder's `appx` target) alongside direct downloads. Sign direct
downloads from today so reputation starts accruing now.

---

## Which provider — eligibility decides

### Option A — Microsoft Artifact Signing (formerly Trusted Signing) · ~$9.99/mo

Microsoft's recommended service: keys in an HSM, no hardware token, CI-native,
and `electron-builder` 26 supports it natively (`win.azureSignOptions`,
signing through the `TrustedSigning` PowerShell module that electron-builder
installs itself at build time).

**Eligibility (the catch):**
- **Individuals: United States or Canada only.** The Azure billing account
  must be an *Individual* type whose legal name/address matches your
  government ID.
- **Organizations:** US, Canada, EU, UK, Australia, New Zealand, Japan, South
  Korea, Singapore, Switzerland, Norway, Israel. (Microsoft's
  [quickstart](https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart);
  an older code-signing page lists only US/CA/EU/UK — the quickstart is newer.)
  The old "3 years in business" rule appears to have been dropped at GA, but
  verify on the quickstart when you apply.
- Identity validation takes **1–20 business days**.

**If the business is registered in India, this is not available today** unless
you sign through an entity in an eligible region. Use Option B.

Setup, once eligible:
1. Azure → create a **Resource group** → **Artifact Signing account** (Basic SKU).
2. In the account: **Identity validation** (Public Trust) → wait for approval.
3. **Certificate profile** → type *Public Trust* → note its **name**.
4. **Microsoft Entra** → App registration (service principal) → client secret.
   On the Artifact Signing account, give it the role
   **"Trusted Signing Certificate Profile Signer"**.
5. GitHub repo → Settings → Secrets → add:

| Secret | Value |
|---|---|
| `AZURE_TENANT_ID` | Entra tenant id |
| `AZURE_CLIENT_ID` | the app registration's client id |
| `AZURE_CLIENT_SECRET` | its client secret |
| `WIN_SIGN_ENDPOINT` | your account's regional endpoint, e.g. `https://eus.codesigning.azure.net` |
| `WIN_SIGN_ACCOUNT` | the Artifact Signing **account** name |
| `WIN_SIGN_PROFILE` | the certificate **profile** name |
| `WIN_SIGN_PUBLISHER` | the certificate's exact subject, e.g. `CN=Orderly Technologies, O=Orderly Technologies, L=…, C=IN` |

That's it — the next `desktop-release` run signs. The workflow refuses to
publish a "signed" build whose installer does not verify as `Valid` and
timestamped (`Get-AuthenticodeSignature`), so a misconfiguration fails loudly
instead of shipping half-signed.

### Option B — SSL.com eSigner (OV, cloud HSM, available worldwide) · ~$130–250/yr

For developers outside Artifact Signing's regions (India included), Microsoft
points at OV certificates from traditional CAs. Since 2023 those keys must live
on hardware, which kills "a .pfx in CI" — the CI-friendly answer is a **cloud
signing service**. SSL.com eSigner is the common one: an OV Code Signing cert
held in their HSM, signed from CI with their `CodeSignTool` CLI (Java), with
TOTP as the second factor. Individuals and organizations worldwide.

The workflow uses electron-builder's custom sign hook
(`desktop/scripts/win-sign-esigner.js`, wired as `win.signtoolOptions.sign`)
which calls CodeSignTool for **every file electron-builder signs** (the app exe
and the NSIS installer), so the whole package is signed, not just the setup
exe. It is a no-op when the secrets are absent.

Setup:
1. Buy an **OV Code Signing certificate** at SSL.com; complete their
   organization/individual validation; enroll it in **eSigner**.
2. In the eSigner dashboard: note the **Credential ID**, and set up a **TOTP
   secret** (the QR's secret string, not a 6-digit code) for automated signing.
3. GitHub secrets:

| Secret | Value |
|---|---|
| `ESIGNER_USERNAME` | your SSL.com account username |
| `ESIGNER_PASSWORD` | its password |
| `ESIGNER_TOTP_SECRET` | the eSigner TOTP secret |
| `ESIGNER_CREDENTIAL_ID` | the certificate's eSigner credential id |

The workflow downloads CodeSignTool only when these are set. (SSL.com offers a
sandbox environment for dry runs; it needs their sandbox credentials and the
sandbox endpoints in CodeSignTool's `code_sign_tool.properties` — a manual
step, not automated here. Point the repo variable `CODESIGNTOOL_URL` at a
direct zip URL if SSL.com ever moves the download page.)

Note on signing in place: CodeSignTool prompts before overwriting its input,
which would hang CI, so the hook signs into a temp directory and moves the
result over the original.

### Option C — any other cloud signer (DigiCert KeyLocker, Certum, …)

Same hook: `desktop/scripts/win-sign-esigner.js` is written so a different CLI
is a small change (one `buildArgs` function). Ask and I'll add it.

**Precedence in the workflow:** Artifact Signing secrets → Option A; else
eSigner secrets → Option B; else unsigned (with a `::warning::` in the run).

---

## What the workflow does, step by step

1. **Prepare Windows signing** — reads the secrets, decides A / B / unsigned,
   exports `WIN_SIGNED` and a human `WIN_SIGNING_NOTE` (shown in the release
   summary), and for B downloads CodeSignTool.
2. **Build x64 NSIS installer** — `npm run build:win` (builds the C# helper,
   then electron-builder). For A, `--config.win.azureSignOptions.*` overrides
   are passed on the command line so nothing account-specific lives in
   `package.json`. For B, the hook signs each file as electron-builder produces
   it.
3. **Verify the installer's signature** — `Get-AuthenticodeSignature` must be
   `Valid` and timestamped when `WIN_SIGNED=true`, or the job fails.
4. Upload + `latest-win.json` as before; the summary states exactly how the
   build was signed.

Nothing changes for the macOS job or an unsigned Windows build.

---

## Verifying a shipped installer yourself

```powershell
Get-AuthenticodeSignature .\aanya-desktop-1.0.xx-x64-setup.exe | Format-List Status, SignerCertificate, TimeStamperCertificate
# Status should be Valid; SignerCertificate.Subject should be your publisher.
```

Right-click → Properties → **Digital Signatures** shows the same.

## Timeline expectations

- Day 0 after the first signed release: users still see a SmartScreen prompt,
  **but with your name on it**, and Smart App Control users can now run it.
- Weeks 2–6, with steady downloads: the prompt fades for the file hash, then
  for the publisher — later versions signed with the same identity inherit it.
- Zero warnings from day one: Microsoft Store listing.
