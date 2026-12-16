# Cognitrix desktop app

A Tauri 2 shell around the existing React UI. The Python engine (FastAPI API +
the task worker) is frozen with PyInstaller into `src-tauri/engine/` and
bundled as a resource; the app starts it on `127.0.0.1:48210` (or a free port)
and loads the UI the engine serves.

```
desktop/
  splash/                 start screen shown while the engine boots or if it fails
  scripts/build_engine.py builds frontend/dist, then the engine with PyInstaller
  scripts/smoke_engine.py starts the built engine and checks it serves the UI
  cognitrix-engine.spec   PyInstaller spec (one folder, not one file)
  src-tauri/              Rust: engine lifecycle, tray, Alt+Space quick ask,
                          notifications, start at login, desktop settings
```

## Build the installers

Needs Python 3.11–3.13, Node 22 with pnpm, and Rust (stable). Build on the OS
you're targeting: PyInstaller can't cross-compile the engine.

```
pip install . pyinstaller
python desktop/scripts/build_engine.py
python desktop/scripts/smoke_engine.py   # optional check
cd desktop
npm ci
npx tauri build --bundles nsis,msi          # Windows -> bundle/{nsis,msi}/
npx tauri build --bundles deb,rpm,appimage  # Linux   -> bundle/{deb,rpm,appimage}/
npx tauri build --bundles app,dmg           # macOS   -> bundle/{macos,dmg}/
```

For the AppImage, put the engine's library folders on `LD_LIBRARY_PATH` first
(see the workflow's "AppImage bundler" step). Linux also needs the WebKitGTK build libraries:
`sudo apt install libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev patchelf libxdo-dev`.

The `desktop` GitHub Actions workflow builds all of them (Windows, Ubuntu 22.04,
Apple-silicon macOS and Intel macOS). Each run uploads `cognitrix-windows`,
`cognitrix-linux`, `cognitrix-macos` and `cognitrix-macos-intel` artifacts, and a published release gets the installers
attached. It runs on PRs that touch the desktop code, on releases, and from
the Actions tab.

### Self-update

The app can update itself from GitHub releases once update signing is set up.
This is Tauri's own update signature, separate from Windows and Apple code
signing. Do it once:

1. On your computer run `npx tauri signer generate -w cognitrix-update.key` in
   `desktop/`. It prints a public key and writes the private key to the file.
2. In the GitHub repository settings add the private key file's contents as
   the secret `TAURI_SIGNING_PRIVATE_KEY` (and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`
   if you set a password), and the public key as the variable
   `TAURI_UPDATER_PUBKEY`.
3. Keep the private key safe. Apps only accept updates signed with it, so if
   it is lost, people have to install the next version by hand.

From the next release on, the workflow attaches signed update files and a
`latest.json`, and installed apps offer the update under Settings, Desktop
app. Apps installed from a release made before this was set up, `.deb` and
`.rpm` installs, and local builds don't update themselves: they show a link
to the releases page instead.

### Code signing

The workflow signs the Windows and macOS builds when the secrets below are
set in the repository settings (Secrets and variables, Actions). Each OS is
independent, and without its secrets it builds unsigned as before. Unsigned,
Windows SmartScreen asks for "Run anyway", and macOS says the app "is damaged"
until you run `xattr -cr /Applications/Cognitrix.app` once after installing.

**Windows**, one of these two:

- *Azure Artifact Signing* (formerly Trusted Signing; recommended, about
  $10 a month, no hardware token). Create an Artifact Signing account and a
  "Public Trust" certificate profile in Azure, finish identity validation, and
  give an app registration the "Artifact Signing Certificate Profile Signer"
  role on the account. Then add:
  - secrets `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET` (the app registration)
  - variables `AZURE_SIGNING_ENDPOINT` (for example `https://eus.codesigning.azure.net`),
    `AZURE_SIGNING_ACCOUNT`, `AZURE_SIGNING_PROFILE`
- *A code-signing certificate you can export as a `.pfx`* (only older
  certificates; ones issued since mid-2023 live on a hardware token and can't
  be used from CI):
  - secret `WINDOWS_CERTIFICATE`: the `.pfx` in base64 (`certutil -encode cert.pfx cert.txt`,
    then paste the text between the BEGIN/END lines)
  - secret `WINDOWS_CERTIFICATE_PASSWORD`

The app, its engine, and the `.exe`/`.msi` installers are all signed.

**macOS** (needs an Apple Developer Program membership, $99 a year):

- secret `APPLE_CERTIFICATE`: a "Developer ID Application" certificate with its
  private key, exported from Keychain Access as `.p12`, in base64
  (`base64 -i cert.p12 | pbcopy`)
- secret `APPLE_CERTIFICATE_PASSWORD`: the password you gave the `.p12`
- for notarization (without it macOS still blocks the download), either
  - an App Store Connect API key (Users and Access, Integrations, Team Keys,
    "Developer" access): secret `APPLE_API_PRIVATE_KEY` (the `.p8` file's
    text), variables `APPLE_API_KEY_ID` and `APPLE_API_ISSUER`; or
  - an Apple ID: secrets `APPLE_ID` and `APPLE_PASSWORD` (an app-specific
    password from account.apple.com), variable `APPLE_TEAM_ID`

Every binary in the bundled engine is signed with the hardened runtime
(`src-tauri/engine.entitlements`), then Tauri signs and notarizes the app.
`src-tauri/Entitlements.plist` keeps the microphone working for voice input.

## Develop

- UI only: run `cognitrix --web` (or `python -m cognitrix.desktop engine --port 8000`)
  and `pnpm dev` in `frontend/` as usual. Desktop-only features stay off in a browser.
- Shell against a Python checkout: `COGNITRIX_ENGINE_CMD="python -m cognitrix.desktop" npx tauri dev`
- Shell against an engine that's already running: `COGNITRIX_ENGINE_URL=http://127.0.0.1:8000 npx tauri dev`
- Shell against a live Vite dev server (with hot reload): start `pnpm dev` in `frontend/` and run `COGNITRIX_ENGINE_URL=http://127.0.0.1:8000 COGNITRIX_FRONTEND_DEV_URL=http://127.0.0.1:5173 npx tauri dev` (must be a loopback `http`/`https` origin; invalid values fall back to the engine's built-in UI)

## Where things live

On Windows (on Linux and macOS, the same folders sit under your home folder and the app's config/data folders):

- Engine data (database, task queue, saved settings and keys): `%USERPROFILE%\.cognitrix`
  (shared with the `cognitrix` CLI)
- Agents' working folder (shell + file tools are confined to it): `%USERPROFILE%\Cognitrix` by default, changeable in Settings
- Engine log: `%LOCALAPPDATA%\com.theonlyamos.cognitrix\logs\engine.log`
- Desktop preferences: `%APPDATA%\com.theonlyamos.cognitrix\desktop.json`

## Google and GitHub sign-in

The sign-in and sign-up pages show "Continue with Google/GitHub" once the
provider's OAuth app is set up. An admin adds the client ID and secret in
**Settings > Connections > Connected apps** (the same OAuth client serves
sign-in and connected apps).

Register this redirect / callback URL with each provider:

- Desktop app: `http://127.0.0.1:48210/api/v1/auth/oauth/google/callback`
  (and `.../github/callback`). Google: create a "Web application" OAuth client.
- Web server: `https://<your-host>/api/v1/auth/oauth/<provider>/callback`. Set the
  public address in **Settings > Advanced** when the server sits behind a proxy.

In the desktop app, sign-in opens in your browser and the app picks up the
result when you finish. A verified email that matches an existing account
signs into it. A new email creates an account only when signup is open (the
first account, or **Who can create an account** set to Anyone in Settings > People).
