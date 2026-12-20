# TheDoPixel: Backup Relay

![TheDoPixel Backup Relay banner](docs/media/thedopixel-banner.webp)

[Visit the Project Website](https://dotimothy.github.io/TheDoPixel/)

TheDoPixel (Pixel Relay) is a self-hosted media appliance for safely moving photos,
RAW images, and videos from server folders to a Google Pixel. It tracks each file
through transfer, Android MediaStore discovery, Google Photos verification, and
optional cleanup without deleting the authoritative source originals.

## Why Use an Original Pixel XL?

Google offers unlimited Google Photos backup at **Original Quality** for the
first-generation Pixel. That is the 2016 Pixel and Pixel XL. The trick is to copy
your existing media to the phone so its own Google Photos app performs the upload.
TheDoPixel handles the local transfer, checksum, media scan, and batch tracking.
[Google Photos Backup Quality](https://support.google.com/photos/answer/6220791?co=GENIE.Platform%3DAndroid&hl=en)

Sign in to Google Photos on the Pixel and turn on **Backup**. The default relay
destination is under `DCIM/Camera/PixelRelay`. Verify a small batch in your Google
Photos account and check an item's backup details before sending your full library.
Verify each batch before cleaning up its temporary copies on the Pixel.

## Ethernet and USB Storage Setup

![TheDoPixel host connects through the local network to a router or switch. Ethernet runs to the USB-C hub, which connects to the first-generation Pixel and the 512 GB USB stick.](docs/media/pixel-connections.webp)

- Plug the **USB-C hub** into the Pixel and run **Ethernet** from the hub to the
  router or switch on the relay host's local network. TheDoPixel sends batches
  over **Network ADB**, and the Pixel uses its Ethernet connection to reach Google Photos.
- The **512 GB USB stick** plugs into the same hub. In this setup, Android has
  adopted it as shared storage, where the relay stages its temporary copies.
- The relay host keeps the source originals. The stick holds files while they wait
  for Google Photos backup and batch verification, then gets reused for the next batch.

## Windows Quick Install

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

## First-Time Guide

The dashboard opens this guide automatically the first time you sign in. You can
open it again at any time with **Quick Start** in the top bar.

### Connect the Pixel Over USB

![Animated walkthrough of enabling USB debugging, authorizing the computer, and checking the connection](docs/media/connect-pixel.gif)

1. On the Pixel, open **Settings → About Phone** and tap **Build Number** seven
   times. Open **Developer Options** and enable **USB Debugging**. The menu location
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
   its folder is enabled under **Back Up Device Folders**. [Google Photos Backup Guide](https://support.google.com/photos/answer/6193313)
2. In TheDoPixel, open **Sources** (**Choose Photos** in Simple Mode), add a server
   folder, and scan it. The service account needs read access. Select a few photos
   or videos and use **Create Batch** to test the workflow before a larger transfer.
3. Keep the Pixel connected while TheDoPixel copies and checks the media. When the
   batch is **Ready to Verify**, open Google Photos on the phone and tap your profile
   picture. Wait for **Backup Complete**, then check that the batch files are visible
   in the intended account.
4. Open the batch and select **I Verified This Batch**. When you need to reclaim
   phone storage, purge the verified batch’s temporary copies from TheDoPixel.
   The purge leaves the original files in the source folder.

## Using the Dashboard

This walkthrough uses demo photos from two folders, **Coast** and **Mountains**.
Open `http://127.0.0.1:8741` on the server and sign in with the local administrator
account created during installation. The steps below use the Simple Mode labels.

1. Open **Choose Photos**. Use **Browse Server** or enter the absolute path to a
   folder on the server, then select **Add Root**. Repeat for the other folder.
   Use **Upload Media** to bring in files from the computer running your browser.
2. Click **Scan Now** for each folder. The source rows show scan progress and the
   number of media files found. Use **Include None** to reset the source selection,
   then choose the folders individually or click **Include All Available**.
3. Select the files you want, or use **Select All** to select the visible results.
   Review the preflight plan, enter a name such as **Weekend Photos**, and click
   **Create Batch**. The demo selection plans two batch parts because the files
   came from two source folders.
4. Go to **Home → Up Next** to see queued batches. **Backups** shows per-batch
   transfer progress. If the global queue is stopped, click **Start Queue** on Home.

![TheDoPixel Home with two queued demo batches in the Up Next dialog](docs/media/dashboard-walkthrough.png)

### Check Google Photos and Reclaim Space

Open **Home → Google Photos & Storage**. To read the upload status, keep the
Pixel awake with the Google Photos profile menu open, then click **Refresh** in
the **Google Photos Backup Status** panel. When the Pixel shows the remaining count,
the dashboard displays it too. For account-wide used space and quota, connect the
backup account after completing [Google Storage Quota setup](#google-storage-quota).

After checking the media in Google Photos, open **Batch Actions** on Home and
review each batch. **Verify All Completed** and **Clean Up All Verified** appear
when multiple batches are eligible. During cleanup, the dialog shows the files and
space reclaimed. Cleanup removes TheDoPixel’s temporary copies on the Pixel.

### Open the ADB Terminal

Switch to **Advanced**, open **Settings → ADB Terminal**, and click **Connect**.
Type `pwd` at the prompt and press Enter. The same shell stays open for follow-up
commands while transfers continue. Use **Ctrl+C** to interrupt a foreground
command and **Disconnect** to close the shell.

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

## Useful Commands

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
