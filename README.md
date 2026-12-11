<div align="center">

<img src="replica/assets/app_icon.png" width="96" height="96" alt="Infinite Screen Casting icon">

# Infinite Screen Casting

**A compact Windows screen-mirroring client powered by scrcpy and ADB.**

USB and Wi-Fi mirroring · LAN device discovery · Brightness control · File and folder transfer · APK installation

</div>

## Overview

Infinite Screen Casting is a lightweight Windows desktop client for Android devices. It provides a simple interface for connecting over USB or Wi-Fi and controlling scrcpy without using the command line.

The distributed release is a **single executable** with scrcpy 5.0.1 and ADB embedded. No separate scrcpy or ADB installation is required.

## Features

- **USB mirroring** with automatic device detection
- **Wi-Fi mirroring** with LAN scanning and manual IP connection
- **Double-click to mirror** directly from the device list
- **Brightness control** for the connected device
- **File and folder transfer** to `/sdcard/Download`, with recursive folders, progress and cancellation
- **APK installation**, including signature-conflict recovery
- **Screenshots and keyboard input**
- **Compact blue interface** with device battery, Android version, and connection status

## Download

Download `Infinite-Screen-Casting.exe` from the latest release:

- [bdpq/Quickmirror Releases](https://github.com/bdpq/Quickmirror/releases)
- [bdpqer/Quickmirror Releases](https://github.com/bdpqer/Quickmirror/releases)

Current version: **6.0.0.2**

## Requirements

- Windows 10 or Windows 11 (64-bit)
- An Android device with USB debugging enabled
- A USB data cable for USB mode
- The correct manufacturer USB driver for USB mode
- The computer and Android device on the same network for Wi-Fi mode

> Wi-Fi mode does not require a USB driver. USB mode may require a driver supplied by your device manufacturer.

## Usage

### Connect over USB

1. Enable **Developer options** and **USB debugging** on your Android device.
2. Connect the device to the computer with a USB data cable.
3. Approve the USB debugging authorization prompt on the device.
4. The device should appear automatically in Infinite Screen Casting.
5. Double-click the device card to start mirroring.

### Connect over Wi-Fi

1. Connect the computer and Android device to the same LAN.
2. Enable **Wireless debugging** on the device, or connect once over USB and run:

   ```bash
   adb tcpip 5555
   ```

3. Click **Scan Wi-Fi** in Infinite Screen Casting.
4. Select the detected device, or enter its IP address manually.
5. Double-click the device card to start mirroring.

The application scans the local subnet for devices with the ADB TCP port open. Firewall settings and network isolation may prevent discovery on some networks.

### Send files or folders

1. Open the **Shortcuts** tab.
2. Click **Select File** or **Select Folder**.
3. Adjust the remote directory if needed. The default is `/sdcard/Download`.
4. Click **Send**.

When sending a folder, it is copied to `/sdcard/Download/<folder name>` with its subdirectories preserved. If that folder already exists, you can merge and overwrite, create a timestamped folder, or cancel. Transfer progress is shown below the remote directory field, and **Cancel** stops an active transfer.

## Build from Source

### Requirements

- Python 3.13 (tested)
- PyInstaller 6.x
- Windows 10 or Windows 11

The required scrcpy and ADB runtime files are already included under `replica/assets/runtime/`.

### Steps

```bash
python -m pip install pyinstaller
python replica/build.py
```

The build script creates a single-file executable in the project root:

```text
Infinite Screen Casting.exe
```

## Project Structure

```text
Quickmirror/
├── README.md
└── replica/
    ├── app.py
    ├── build.py
    └── assets/
        ├── app_icon.ico
        ├── app_icon.png
        ├── runtime_badge.png
        └── runtime/
            └── scrcpy-win64-v5.0.1/
                ├── adb.exe
                ├── scrcpy.exe
                ├── scrcpy-server
                └── ...
```

## How It Works

- Python and Tkinter provide the desktop interface.
- ADB handles device discovery, connection, file transfer, and APK installation.
- scrcpy provides low-latency Android screen mirroring.
- PyInstaller packages the application and runtime into one executable.
- A background polling thread detects USB device changes and updates the interface.

## Troubleshooting

### USB device is not detected

- Use a USB data cable rather than a charge-only cable.
- Install the manufacturer's USB driver.
- Enable USB debugging and approve the computer's RSA prompt.
- Run `adb devices` from the bundled runtime directory to check ADB visibility.

### Wi-Fi device is not found

- Confirm both devices are on the same subnet.
- Disable network isolation or guest-network client separation.
- Check that the device is listening on TCP port `5555`.
- Try entering the device IP address manually.

### File is rejected as an invalid APK

- Confirm the device's Android version supports the APK.
- If prompted about a signature conflict, the application can uninstall the existing package and reinstall it. This removes the existing app's local data.

## Third-Party Components

- [scrcpy](https://github.com/Genymobile/scrcpy) — Apache License 2.0
- Android Debug Bridge (ADB)
- SDL and FFmpeg libraries bundled with scrcpy

Refer to the bundled license files for the corresponding third-party terms.
