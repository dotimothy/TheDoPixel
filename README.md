# TheDoPixel

TheDoPixel (Pixel Relay) is a self-hosted media appliance for safely moving photos,
RAW images, and videos from server folders to a Google Pixel. It tracks each file
through transfer, Android MediaStore discovery, Google Photos verification, and
optional cleanup without deleting the authoritative source originals.

## Windows quick install

Requirements: Windows 10/11 or Windows Server 2016+, an internet connection, and
WinGet (included with current Windows releases).

Double-click `install-windows.bat`, or open Command Prompt in the cloned project
folder and run:

```bat
install-windows.bat
```

The installer adds missing prerequisites through WinGet (`uv`, Node.js LTS, and
Google Android Platform Tools), creates the locked Python 3.13 environment, builds the
dashboard, and starts TheDoPixel. The first start prompts you to create the local
administrator.

Python 3.13 is downloaded automatically by `uv` if needed. The Windows installer
and launcher explicitly select it because the locked native dependencies,
including `httptools`, do not include Python 3.15 Windows wheels. If a previous
installation failed while building `httptools` with Python 3.15, rerun
`install-windows.bat`; `uv` replaces the incompatible `.venv` automatically.

After installation, start it by double-clicking `pixel-relay.cmd` or running:

```powershell
.\pixel-relay.cmd
```

Use `-SkipAdb` with the installer if the appliance will use FTP exclusively, or
`-NoStart` to install without starting the server:

```bat
install-windows.bat -SkipAdb -NoStart
```

The batch file forwards all options to the PowerShell installer, so the existing
`.ps1` entry point remains available for scripted deployments.

Runtime state defaults to `%LOCALAPPDATA%\PixelRelay`. Browser uploads default to
the repository's `data` folder unless `PIXEL_RELAY_IMPORT_ROOT` is configured.

## macOS and Linux

Run the cross-platform installer from the cloned project folder:

```bash
chmod +x install-unix.sh
./install-unix.sh
```

On macOS, you can instead double-click `install-macos.command`. If macOS blocks
the first launch, Control-click the file, choose **Open**, then confirm **Open**.

On macOS it uses Homebrew, installing Homebrew first when necessary. On Linux it
supports apt, dnf, yum, pacman, zypper, and apk. Missing `uv`, Node.js/npm, and
Android Platform Tools are installed before the locked Python environment and
dashboard are built.

Use `--skip-adb` for an FTP-only appliance or `--no-start` to install without
starting the service:

```bash
./install-unix.sh --skip-adb --no-start
```

After installation, start TheDoPixel with `./pixel-relay`. The first start prompts
you to create the local administrator and opens `http://127.0.0.1:8741`.

## First-time guide

The dashboard opens this guide automatically the first time you sign in. You can
open it again at any time with **Quick start** in the top bar.

### Connect the Pixel Over USB

![Animated walkthrough of enabling USB debugging, authorizing the computer, and checking the connection](docs/media/connect-pixel.gif)

1. On the Pixel, open **Settings → About phone** and tap **Build number** seven
   times. Open **Developer options** and enable **USB debugging**. The menu location
   depends on the Android version. [Android developer options guide](https://developer.android.com/studio/debug/dev-options.html)
2. Connect the unlocked Pixel to the computer running TheDoPixel with a USB data
   cable. Tap **Allow** when the phone asks to authorize USB debugging.
3. In TheDoPixel, select **USB** as the connection method and click **Save Settings**.
   Open **Overview** and confirm the phone shows **Connected**. In Simple Mode,
   these screens are called **Setup** and **Home**.

If Overview reports that /sdcard is unavailable, unlock the Pixel with its PIN
after startup, reconnect any adopted storage, and refresh the device.

### Transfer, Back Up, and Verify

![Animated walkthrough of creating a batch, checking Google Photos, and verifying the backup](docs/media/back-up-with-pixel.gif)

1. On the Pixel, open **Google Photos**, sign in to the account you want to use,
   and turn on **Backup**. If you stage media outside the camera folder, check that
   its folder is enabled under **Back up device folders**. [Google Photos backup guide](https://support.google.com/photos/answer/6193313)
2. In TheDoPixel, open **Sources** (**Choose Photos** in Simple Mode), add a server
   folder, and scan it. The service account needs read access. Select a few photos
   or videos and use **Create Batch** to test the workflow before a larger transfer.
3. Keep the Pixel connected while TheDoPixel copies and checks the media. When the
   batch is **Ready to Verify**, open Google Photos on the phone and tap your profile
   picture. Wait for **Backup complete**, then check that the batch files are visible
   in the intended account.
4. Open the batch and select **I Verified This Batch**. When you need to reclaim
   phone storage, purge the verified batch’s temporary copies from TheDoPixel.
   The purge leaves the original files in the source folder.

## Configuration

Copy `.env.example` to `.env` to override defaults. Important settings include:

- `PIXEL_RELAY_CONNECTION_MODE`: `usb`, `network`, or `ftp`
- `PIXEL_RELAY_DEVICE_SERIAL`: ADB serial such as `192.168.1.35:5555`
- `PIXEL_RELAY_ADB_PATH`: path to `adb` or `adb.exe`
- `PIXEL_RELAY_IMPORT_ROOT`: durable location for browser-uploaded originals
- `PIXEL_RELAY_DATA_DIR`: database, logs, sessions, and local appliance state
- `PIXEL_RELAY_PUSH_TIMEOUT_SECONDS`: timeout for large media transfers

The service binds to `0.0.0.0:8741` by default so other devices on the LAN can use
the dashboard. Keep it on a trusted network or place it behind an authenticated TLS
reverse proxy.

### Google Storage Quota

1. Enable the Google Drive API in a Google Cloud project and configure its OAuth
   consent screen. If the project is in Testing, add your backup account as a test user.
2. Create a **Web application** OAuth client. Register
   `http://127.0.0.1:8741/api/v1/google-storage/callback` as an authorized redirect URI.
   If you use a different loopback address or an HTTPS dashboard, register that
   origin with the same callback path and set `PIXEL_RELAY_GOOGLE_OAUTH_ORIGIN`.
3. Set `PIXEL_RELAY_GOOGLE_OAUTH_CLIENT_ID` and `PIXEL_RELAY_GOOGLE_OAUTH_CLIENT_SECRET`
   in `.env`, then restart TheDoPixel. Open the dashboard at the configured origin.
4. Go to **Home → Google Photos & Storage → Connect Google Account** and sign in
   with the account the Pixel uses for backup.

The quota reports total usage across Google services. Google may report a shared
quota for pooled Workspace accounts. The Google Photos-only usage can still be
recorded manually.

## Useful commands

```powershell
.\pixel-relay.cmd doctor
.\pixel-relay.cmd device status
.\pixel-relay.cmd source list
.\pixel-relay.cmd backup create
.\pixel-relay.cmd clean logs
```

On macOS and Linux, use the same commands through `./pixel-relay`:

```bash
./pixel-relay doctor
./pixel-relay device status
./pixel-relay source list
./pixel-relay backup create
./pixel-relay clean logs
```

## Development

```bash
uv sync --extra dev
uv run ruff check backend
uv run pytest
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build
```

Source media is never included in application-state backups and is never removed by
source cleanup operations.
