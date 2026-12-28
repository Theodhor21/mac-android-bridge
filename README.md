# Mac Android Bridge

Copy files **between your Mac and your Android phone, in both directions**, by picking exactly the ones you want. Your Mac is on one side, the phone on the other, with photo thumbnails. Select files, click **Copy**, or drag them across.

No cloud, no account, no app on the phone: it uses `adb` over USB (or Wi-Fi).

![Mac Android Bridge: your Mac on the left, the phone on the right](docs/screenshot.png)

<details><summary>▶ See it in action (14 s)</summary>

![Selecting three pictures on the phone and copying them to the Mac](docs/demo.gif)

</details>

- **Both directions:** Mac → phone and phone → Mac.
- **Pick what you want:** click to select, Shift-click for a range, **Select all**. Files or whole folders.
- **Photo thumbnails** for both sides, read from the photo's built-in preview so even large folders load fast.
- **Progress bar** with time left, and a **Stop** button. A stopped or failed copy leaves no half-copied file behind.
- **Never overwrites:** a file that's already there (same name and size) is skipped. A *different* file with the same name is kept, and the new one is saved as `photo (2).jpg`.
- **Keeps dates:** photos copied to the Mac keep their original date. Photos copied to the phone's Camera folder show up in Google Photos.
- **Checks free space** before copying.
- **Leaves nothing running:** it closes itself when you close the tab (or press **Quit**), and stops adb's background helper again if it wasn't running before.

Looking for something simpler? [mac-to-android](https://github.com/Theodhor21/mac-to-android) is a drag-and-drop icon that sends photos and files to the phone in one step.

## Install

1. **Install adb** (Android platform-tools):
   ```sh
   brew install --cask android-platform-tools
   ```
   (Android Studio's copy in `~/Library/Android/sdk/platform-tools` works too.)

2. **Get it and build the app:**
   ```sh
   git clone https://github.com/Theodhor21/mac-android-bridge.git
   cd mac-android-bridge
   ./build.sh --install      # builds "Mac Android Bridge.app" and copies it to /Applications
   ```
   It uses the Python 3 that comes with Apple's Command Line Tools (already there if you have Homebrew). There's nothing else to install.

   Or run it without the app: `python3 bridge.py`.

## Set up the phone (once)

1. **Settings → About phone →** tap **Build number** 7 times to turn on Developer options.
2. **Settings → System → Developer options →** turn on **USB debugging**.
3. Plug the phone into the Mac, unlock it, and tap **Allow** on the "Allow USB debugging?" prompt. Tick **Always allow from this computer**.
4. Optional: in Developer options, turn on **Disable adb authorization timeout**; otherwise Android forgets the Mac after about 7 days without connecting.

## Use

Open **Mac Android Bridge**. A page opens in your browser:

- **Left: This Mac. Right: Phone.** Use the shortcuts (Downloads, Camera, Screenshots…), the path bar, **↑**, or double-click a folder to move around.
- **Select** what you want to copy, then open the folder it should go to **on the other side**.
- Click **Copy to Phone →** or **← Copy to Mac**, or drag the selected tiles onto the other side.

With several phones connected, choose one at the top. A phone that hasn't allowed this Mac yet is listed as "tap Allow on the phone".

## Privacy and safety

The page runs only on this Mac: it listens on `127.0.0.1` (not your network) on a random port and only answers requests carrying a secret token, which it creates fresh each time it starts. Nothing is uploaded anywhere. Log: `~/Library/Logs/MacAndroidBridge.log`.

## Troubleshooting

- **"tap Allow on the phone" / no phone listed:** unlock the phone and tap **Allow** (tick *Always allow*), then press **↻**. No prompt? Unplug and replug, or run `adb kill-server` and plug in again.
- **No thumbnail:** videos and some formats show an icon instead.

## How it works

`bridge.py` is a single, dependency-free Python script: a small local web server plus the page, which runs `adb` for listing, thumbnails, `adb pull -a` and `adb push`. `build.sh` wraps it in a tiny AppleScript app (`launcher.applescript`) that starts it.

## License

[MIT](LICENSE)
