# zoomrec

**Record Zoom meetings on your Mac with one command, without interrupting your workflow
.**

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![macOS 13+](https://img.shields.io/badge/macOS-13%2B-000000?logo=apple&logoColor=white)
[![MIT License](https://img.shields.io/badge/License-MIT-2EA44F)](LICENSE)

[Setup](#setup) · [Usage](#use) · [Limitations](#known-limitations) · [Development](#for-developers-running-the-tests)

```bash
zoomrec 100
```

This opens OBS, records the Zoom app for 100 minutes, then stops and saves the video.
The number is how many minutes to record, and it can be any whole number from 1 up. For example,
`zoomrec 5` records for 5 minutes and `zoomrec 120` records for 2 hours.

Press **Ctrl+E** to stop early. The recording is still saved.

## What it does

- Records Zoom and its sound when OBS is configured as described below
- Keeps recording while you use other apps in full screen, switch desktops or open Mission Control
- Mutes OBS's global microphone inputs
- Makes OBS find Zoom again before each recording, even if you opened Zoom after OBS
- Checks that OBS is really recording before it says so
- Warns you if there's no sound for 60 seconds, or if Zoom's picture is lost for 15 seconds
- Keeps the Mac awake until it's done

## Known limitations

- **Minimizing or hiding Zoom** (the yellow button, or `Cmd+H`) freezes the picture, because Zoom
  itself stops drawing. The sound continues, and `zoomrec` [can warn you](#optional-the-minimize-warning).
  Cover Zoom with other windows instead.
- **Zoom's minimal view** isn't recorded. The recording holds the last picture until you leave it.
- **Mission Control:** the recording holds the last picture while it's open. The sound continues.
  Zoom sometimes stays frozen afterwards. `zoomrec` then restarts the capture, which can drop about
  half a second of sound.
- **Lost connection:** if OBS closes during a recording, `zoomrec` tells you, but doesn't reconnect.
- **Mac only.**

## How it works

```text
zoomrec  <-- WebSocket (127.0.0.1) -->  OBS  <-- picture + sound --  Zoom
```

OBS does the recording. `zoomrec` is a small Python remote control for it, using
OBS's built-in WebSocket server.

OBS's Application Capture films the desktop you're looking at, so its picture turns black when
another app is in full screen. While recording, `zoomrec` switches OBS to Window Capture, which films
Zoom's meeting window itself, on whichever desktop it is. If the meeting moves to a new window,
`zoomrec` follows it within about 15 seconds. When it's done, it switches OBS back.

## Setup

### Requirements

- A Mac with macOS 13 or later. Windows and Linux aren't supported.
- [OBS](https://obsproject.com)
- The Zoom app
- Python 3.9 or any later version

Tested on an Apple Silicon Mac with macOS 26, OBS 33 and Zoom 7.2, on the built-in screen only.

### Configure OBS (once)

1. Create a dedicated scene for Zoom and select it. Add a **macOS Screen Capture** source and
   keep that name. Set **Method** to **Application Capture** and **Application** to **Zoom**.
   `zoomrec` changes the method while it records, and then changes it back.
2. Leave Zoom as the only active capture source. In **Settings > Audio**, disable any global
   desktop audio or other audio inputs you do not want to record. Remove or mute any additional
   microphone, audio, camera or screen sources in the scene. Check the OBS Audio Mixer before
   recording: only the Zoom source should contribute audio. `zoomrec` automatically mutes the
   global microphone inputs, but it does not inspect or mute every manually added source.
3. Open **Tools > WebSocket Server Settings**, tick **Enable WebSocket server**, and
   keep authentication on.

### Install

In Terminal, from this folder:

```bash
python3 -m venv ~/.zoomrec
~/.zoomrec/bin/pip install .
echo 'alias zoomrec="$HOME/.zoomrec/bin/zoomrec"' >> ~/.zshrc
source ~/.zshrc
```

### Optional: the minimize warning

To notice that Zoom was minimized, `zoomrec` needs your terminal app to be turned on in **System
Settings > Privacy & Security > Accessibility**. macOS may also ask once to let it control "System
Events". Without this, everything else works, but you won't get that warning.

## Use

1. Join the meeting in the Zoom app, and tell the host you're recording.
2. Run `zoomrec 100` and leave the Terminal window open.

### Using your Mac while it records

- **You can** use any app in full screen, including Zoom, switch desktops, open Mission Control,
  cover Zoom with other windows, or make its window small.
- **Don't** minimize or hide Zoom, or use its minimal view. The picture stops until you open it again.

### Options

You don't need these for normal use.

- `--silence 120` waits 120 seconds, instead of 60, before warning that there's no sound.
- `--window "[Zoom] Some title"` records the window whose name starts with this text. It's only for
  when `zoomrec` can't find the meeting by itself. It then prints the names you can choose from.
- `--source "My Zoom"` is only for people who gave the OBS source a different name. In OBS, each
  thing you record is called a *source*, and `zoomrec` looks for the one named
  `macOS Screen Capture`. If yours is called `My Zoom`, run `zoomrec 100 --source "My Zoom"`.

### After an update of macOS, OBS or Zoom

`zoomrec` uses only documented features of macOS and OBS, so most updates shouldn't affect it. The
part most likely to change is the name of Zoom's meeting window. If `zoomrec` can't find it, it
still records all of Zoom, and prints the names of Zoom's windows. Pick the meeting with `--window`.
You don't need to change the code. To make it permanent, add it to the alias in `~/.zshrc`:

```bash
alias zoomrec="$HOME/.zoomrec/bin/zoomrec --window '[Zoom] New Title'"
```

## Good to know

- `zoomrec` reads the WebSocket password from OBS's own settings file. It isn't copied,
  printed or sent anywhere except to OBS on the same Mac.
- OBS's WebSocket server can also be reached from your local network, so keep its password on.
- Recordings go to the folder set in OBS, under **Settings > Output**. Any folder works, and
  `zoomrec` prints the full path when it's done.
- If OBS's Output Timer is on, the shorter of the two times wins.
- Recording rules differ between places and schools. Ask before you record or share.

## For developers: running the tests

You don't need this to use `zoomrec`. If you change the code, the tests check that its main
parts still work. They take under a second and don't need OBS or Zoom.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

The second line installs `zoomrec` and pytest, the tool that runs the tests. The third line runs
every test in the `tests` folder.

---

Found a bug or have an idea? [Open an issue](https://github.com/Yoavsol/zoomrec/issues).
