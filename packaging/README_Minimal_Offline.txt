CaptureBridge Hub - Minimal Offline Portable

Use this package when the target PC should not need internet access or a Python
installation.

Start:
  1. Extract the ZIP.
  2. Download the Android APK from the latest CaptureBridge Android release:
     https://github.com/USTP-Biomechanics/CaptureBridge-Android/releases/latest
  3. Install the downloaded APK on the phone. If Android asks, allow installing
     this APK from the file manager or browser you are using.
  4. Connect through authorized USB debugging/ADB reverse, or keep the PC and
     phone on an isolated, trusted private Wi-Fi or LAN.
  5. Double-click Run_CaptureBridge_Hub.bat on the PC.
  6. Allow Windows firewall access on Private networks if prompted.
  7. Start the CaptureBridge Android app and confirm the phone appears in the hub.

Optional FastM2S Live (development builds)
  The portable runtime covers Hub acquisition. Install FastMesh2Sim separately
  on Windows with its approved model files and GPU engines. No weights or
  FastMesh2Sim installation are bundled here.
  Select a phone under Streams. In Settings > Installation, verify the folder
  containing fastm2s.bat. Click Start FastM2S Live. Leave frame_api off.
  The preview defaults to 30 fps. For experimental phone calibration use
  CaptureBridge Sensors on a fixed rear camera at 1x and current FastM2S.
  Missing camera inputs use visual calibration. Hold still after moving
  the camera. Use Recalibrate if a move goes undetected.
  Local programs can read that preview and any attached camera and motion
  measurements while Live runs. To disable sensor requests set
  phone_stream.sensor_calibration to false and restart. Use Settings >
  OpenSim angles for graphs and Display and feedback for a target range.
  Detach moves the view to another screen. Stop live restores raw video.
  The overlay stays on the PC and the recording remains unchanged.

Network ports:
  - TCP 6000 for phone control and file transfer
  - UDP 6000 for phone discovery
  - UDP 6101 for Wi-Fi phone live preview streams
  - TCP 6101 for USB/ADB reverse phone live preview streams

If phones do not appear or previews do not show frames, check that Windows uses
the Private network profile and allows inbound TCP 6000, UDP 6000, and UDP
6101.

USB connection:
  - USB needs Android SDK Platform-Tools (adb.exe) on the PC; this package does
    not include it. Install it with Android Studio (SDK Manager), with
    "winget install Google.PlatformTools", or extract the Platform-Tools ZIP
    from https://developer.android.com/tools/releases/platform-tools so that
    its platform-tools folder sits next to Run_CaptureBridge_Hub.bat. You can
    also set phone_transport.adb_path in app\app_config.json to adb.exe or to
    its folder.
  - "USB unavailable: adb.exe not found" in the Hub means no adb.exe was found.
    The Hub searches again every 10 seconds and Wi-Fi keeps working. Restart
    the Hub after a winget install so it sees the new PATH.
  - USB forwarding lost after an adb restart or cable replug is re-created
    automatically within one poll (3 seconds by default).

Security:
  - The current protocol is not authenticated or encrypted.
  - Do not expose these ports to the internet, guest Wi-Fi, or another
    untrusted network.
  - Prefer authorized USB/ADB reverse for sensitive recordings.
  - Incoming files are accepted only after an operator-requested transfer and
    are published only after their byte count and FILE_DONE message match.

Included:
  - CaptureBridge Hub desktop app
  - Portable CPython runtime
  - tkinter
  - pyserial
  - Pillow for raw phone stream previews
  - numpy and OpenCV for lag-test video analysis
  - lag_test folder for the timing target and reports
  - ArduinoBridge folder with the sketch and Vicon monitor file

Not included:
  - Android client APK, available from:
    https://github.com/USTP-Biomechanics/CaptureBridge-Android/releases/latest
  - Android SDK Platform-Tools (adb.exe) for USB connections
  - Extra model runtime packages

No app executable is generated. The launcher starts the bundled Python runtime
with tcp_arduino_sync.py.
