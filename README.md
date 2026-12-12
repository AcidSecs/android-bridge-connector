# Android Bridge Connector

A small web connector that lets Claude build, test, debug and drive Android phones and emulators on your own computer through adb and Gradle (23 tools: devices, apps, input, screenshots, UI snapshots, logcat, performance, Gradle builds, files, emulators, settings and more). It is the Android Bridge plugin served over the web so cloud sessions and projects can use it.

- Python 3.8 or newer, standard library only. It needs adb (Android platform-tools) already on the computer.
- Files: `ab_server.py` (the 23 tools), `http_gateway.py` (the web front door and the secret-key check).
- It listens only on `127.0.0.1` (your own computer). To let Claude's cloud reach it you must add a tunnel yourself. **Read SETUP.md first.**

## Built-in safety
- Commands that can erase data or change the phone system need confirm true; delete-type words are refused without an APPROVED-DELETE text.
- Without the secret key every request is refused (HTTP 401). The program will not start without a key of at least 24 characters.

## Important
This gives whoever holds the key control of your computer and every phone plugged into it. Treat the key like a password. Read SECURITY.md.
