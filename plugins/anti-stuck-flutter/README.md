# Anti-Stuck for Flutter

A Flutter pack for the `anti-stuck` core plugin (installed with it as a dependency). It stops Claude Code sessions
from fighting over the same phone or emulator, keeps Marionette MCP calls from hanging on a backgrounded or paused
app, gives Flutter builds and test suites sensible time limits, and cleans up runaway `flutter_tester` processes.
Documentation and contributing: <https://github.com/toyaji/anti-stuck>.

## What it does

- **`anti-stuck-flutter`** (taught to Claude by the **device-ledger** skill, which carries its full path) — one ledger that every Claude Code session on the machine shares for real devices, emulators and
  heavy builds: `status`, `attach <device> [flutter attach args]` (launch already-installed app and attach without Xcode/Gradle build), `run <device> [flutter run args]` (if an earlier call was cut off before the app's VM address appeared, it waits for that same app instead of reporting it ready; on a locked iPhone, `run` and `attach` stop at once and ask you to unlock it instead of waiting for a VM address that never comes), `exec <device> -- <cmd>`, `build -- <cmd>` (one at a
  time), `wait <device>`, `release <device>` (releases ownership while keeping a running app alive for 15 min so the next session can reuse it in 0 s; waiters are woken immediately), `stop <device>`, `emu <avd>`
- **Wake on free** — while a session is on a device's waiters list, a background hook watches the ledger and wakes it the
  moment the device is free, even if the session is idle. The trigger is the ledger, not the command text, so a `wait`
  run through a variable or script is watched too, and so is every device the session waits for. All waiting sessions
  are woken and taken off the list; the first one to take the device gets it, the others `wait` again. The watch gives
  up and wakes the session after 29 minutes so nothing waits forever
- **Routing** — `flutter run/attach/install/drive/build`, integration tests, `patrol`, `fastlane`, Gradle installs,
  `adb install`/`reboot`/`shell am|pm|input`, `emulator -avd`, `xcrun simctl boot|install|launch…`, and
  `pkill`/`killall` of Flutter or emulator processes are refused unless they go through `anti-stuck-flutter`
- **Marionette guard** — before each Marionette MCP call, checks within 3 s that the app's VM answers; blocks
  `connect` when the previously connected app is still running but silent; on Android, requires the app to be in
  the foreground
- **Time limits** — Flutter builds, `pod install`, Gradle, Fastlane and integration tests get longer limits
  (each still needs an `# eta:` line, see the core)
- **Cleanup** — orphaned `flutter_tester` processes, or ones older than 30 min, are killed when a session stops

## What it runs, reads and changes on your machine

- **Runs** `python3` and `sh` scripts from this plugin folder. `anti-stuck-flutter` starts `flutter run`, `emulator` and the
  commands you pass to `exec`/`build`; it runs `adb`, `git` (branch and commit of the app being run) and `ps`
- **Network**: HTTP requests to `127.0.0.1` only — the Dart VM service of apps that `anti-stuck-flutter` started — to check they
  respond. Nothing leaves your machine
- **Reads** `android/app/build.gradle(.kts)` of the running app to find its `applicationId`
- **Background watch**: after `anti-stuck-flutter wait`, a hook re-reads the local ledger file every 2 s until the device is free
  or 29 minutes pass. It reads nothing else and has no network access
- **Writes** under `~/.anti-stuck/`: the device ledger and app logs (`state/devices/`), the last Marionette address,
  and this pack's rule files (`packs/flutter/`), refreshed at session start. It never changes `PATH`
- **Stops** an app or emulator when you run `anti-stuck-flutter stop`, when you `release` a device nobody is waiting for,
  or when a device has been left free for 15 min with nobody waiting; then it turns a real Android phone's screen off
  (`adb shell input keyevent KEYCODE_SLEEP`). When a session goes idle it releases its devices but leaves apps running

## Options

`android_package` — set it if the `applicationId` cannot be read from Gradle files.

## Requirements

macOS or Linux with `python3`, the Flutter SDK, and `adb`/Xcode tools for the devices you use. MIT licensed.
