"""Record a Zoom meeting with OBS for a set number of minutes.

OBS does the recording. This script is a remote control: it starts OBS, points it at Zoom's
meeting window, checks that recording really began, warns if the sound or picture is lost, and stops.
"""

import argparse
import base64
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
from pathlib import Path

import obsws_python as obs
import zoomrec_mac as mac
from obsws_python.error import OBSSDKError, OBSSDKRequestError
from websocket import WebSocketException

OBS_CONFIG = Path.home() / (
    "Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json"
)
QUIET = 0.001  # Peak level below this (-60 dB) counts as silence. 1.0 is the loudest.
NO_PICTURE_LIMIT = 15  # Seconds without a picture before a warning.
FROZEN_LIMIT = 3  # Seconds that Zoom gets to move again after Mission Control.
FOLLOW_EVERY = 10  # Seconds between looks for the meeting's window, if the picture stands still.
MEETING_WINDOWS = (  # The start of each name. OBS names a window "[app] title".
    "[Zoom] Zoom Meeting",
    "[Zoom] Zoom Webinar",
    "[zoom.us] Zoom Meeting",  # The app's name in older versions.
    "[zoom.us] Zoom Webinar",
)
WINDOW, APPLICATION = 1, 2  # OBS's numbers for Window Capture and Application Capture.
STILL, LIVE = "zoomrec still", "zoomrec live"  # The names of our temporary OBS sources.
STOP_KEY = b"\x05"  # Ctrl+E, for "end". Ctrl plus a letter is that letter's number: E is 5.
CONNECTION_ERRORS = (OSError, ValueError, WebSocketException, OBSSDKError)

# The library prints full tracebacks for errors that we handle ourselves.
logging.getLogger("obsws_python").setLevel(logging.CRITICAL + 1)


class RecorderError(Exception):
    """A problem to show to the user as one clear line."""


class Alarm:
    """Remembers when the sound (or picture) was last fine, and asks for one warning per loss."""

    def __init__(self, limit, now):
        self.limit = limit
        self.last_fine = now
        self.warned = False

    def fine(self, now):
        self.last_fine = now
        self.warned = False

    def should_warn(self, now):
        if self.warned or now - self.last_fine < self.limit:
            return False
        self.warned = True
        return True


def loudest_peak(inputs, source):
    """Return the loudest channel's peak for one source in an OBS volume message."""
    for item in inputs:
        if item["inputName"] == source:
            # Each channel is [average, peak, peak before the volume slider].
            return max((channel[1] for channel in item["inputLevelsMul"]), default=0.0)
    return 0.0


def look(client, source, filled=0.05):
    """Return a tiny copy of what OBS sees, or None if it sees no window.

    Where OBS sees nothing, its picture is transparent, not black. So a dark meeting still counts
    as a picture. The Mac's menu bar alone (3%) doesn't, so by default 5% must be filled.
    """
    width, height = 64, 36
    try:
        shot = client.get_source_screenshot(source, "tiff", width, height, -1).image_data
    except OBSSDKRequestError:  # OBS has nothing to take a screenshot of.
        return None
    # The pixels start at byte 8. Each is red, green, blue, alpha, and alpha 0 is transparent.
    pixels = base64.b64decode(shot.split(",")[1])[8 : 8 + width * height * 4]
    solid = sum(alpha > 127 for alpha in pixels[3::4])
    return pixels if solid > filled * width * height else None


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}"


def read_settings(path=OBS_CONFIG):
    """Read the server's port and password from OBS's own settings file."""
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        config = {}
    if not config.get("server_enabled", False):
        raise RecorderError(
            "OBS's WebSocket server is off. In OBS, open Tools > WebSocket Server "
            "Settings, tick 'Enable WebSocket server', and click OK."
        )
    password = config.get("server_password", "") if config.get("auth_required") else ""
    return {
        "host": "127.0.0.1",  # This computer only.
        "port": config.get("server_port", 4455),
        "password": password,
        "timeout": 5,
    }


def connect(settings, wait=40):
    """Connect to OBS, opening it first if it isn't running."""
    deadline = time.monotonic() + wait
    opened = False
    while True:
        try:
            client = obs.ReqClient(**settings)
            client.get_record_status()  # Fails while OBS is still loading.
            return client
        except ConnectionRefusedError:
            if not opened:
                print("Opening OBS...")
                if subprocess.run(["open", "-a", "OBS"], check=False).returncode != 0:
                    raise RecorderError("Couldn't open OBS. Is it installed?")
                opened = True
        except CONNECTION_ERRORS as error:
            if "identify" in str(error) or "password" in str(error):
                raise RecorderError("OBS rejected the password. Restart OBS and try again.")
        if time.monotonic() > deadline:
            raise RecorderError("OBS didn't answer. Is it showing a pop-up window?")
        time.sleep(1)


def check_obs(client, source):
    """Before recording: OBS is free, the meeting can be heard, and the microphone can't."""
    if client.get_record_status().output_active:
        raise RecorderError("OBS is already recording. Stop that recording first.")
    names = [item["inputName"] for item in client.get_input_list().inputs]
    if source not in names:
        raise RecorderError(f"OBS has no source called '{source}'. Found: {', '.join(names)}")
    if client.get_input_mute(source).input_muted:
        raise RecorderError(f"'{source}' is muted in OBS, so the recording would be silent.")
    channels = client.get_special_inputs()
    for mic in (channels.mic1, channels.mic2, channels.mic3, channels.mic4):
        if mic and not client.get_input_mute(mic).input_muted:
            client.set_input_mute(mic, True)
            print(f"Muted '{mic}' in OBS.")


def is_open(app_id):
    """Is this Mac app running? If macOS can't tell, assume that it is."""
    script = "on run argv\nreturn application id (item 1 of argv) is running\nend run"
    result = subprocess.run(["osascript", "-e", script, app_id], capture_output=True, text=True)
    return result.stdout.strip() != "false"


class Camera:
    """Points the OBS source at Zoom's meeting window, and keeps it there.

    Application Capture films the desktop that you're looking at, so the picture turns black when
    Zoom isn't on it. Window Capture films the window itself, on whichever desktop it is.
    """

    def __init__(self, client, source, names=MEETING_WINDOWS):
        self.client = client
        self.source = source
        self.names = names
        self.window = None  # The ID of the window being recorded, or None for all of Zoom.
        self.parking = Parking()
        settings = client.get_input_settings(source).input_settings
        self.app_id = settings.get("application")
        self.still = Still(client, source, settings)
        self.cursor = settings.get("show_cursor", True)
        # Leave a source alone if it was set up to record something else.
        self.follows = bool(self.app_id) and settings.get("type") in (WINDOW, APPLICATION)

    def set(self, **settings):
        self.client.set_input_settings(self.source, settings, True)

    def window_names(self):
        """Return {ID: name} for the windows on every desktop, and make OBS look for them again.

        Ask OBS only for "window". Asking for "application" crashes OBS 33 if any app has no ID.
        """
        items = self.client.get_input_properties_list_property_items(self.source, "window")
        return {item["itemValue"]: item["itemName"] for item in items.property_items if item["itemValue"]}

    def aim(self):
        """Before recording: find the meeting, and make OBS record it."""
        if not self.follows:
            return
        if not is_open(self.app_id):
            raise RecorderError(f"The app to record ({self.app_id}) isn't open. Join the meeting first.")
        self.set(show_hidden_windows=True)  # Include windows on other desktops.
        names = self.window_names()
        self.window = find_meeting(names, self.names)
        if self.window is None:
            print(
                "No meeting window yet, so recording all of Zoom. This switches to the meeting when\n"
                "it opens. Is it open already? Then choose its window with --window. For example:"
            )
            for name in sorted({name for name in names.values() if name.lower().startswith("[zoom")}):
                print(f'  --window "{name}"')
        try:
            self.parking.open()
        except mac.MacError as error:
            print(
                f"Note: zoomrec can't keep Zoom's picture moving while you can't see Zoom: {error}.\n"
                "It records anyway, but the picture may freeze while you're in another desktop or\n"
                "a full-screen app, and it does freeze while Zoom is minimized."
            )
        self.restart()
        self.parking.reach(self.window)

    def is_out_of_sight(self):
        """Is the meeting's window on no desktop that shows now? Then Zoom often stops drawing it."""
        try:
            return bool(self.window) and not mac.window_info(self.window)[1]
        except mac.MacError:
            return False

    def follow(self):
        """While recording: if the meeting moved to another window, go after it."""
        if not self.follows:
            return
        names = self.window_names()
        if not names:  # macOS didn't answer.
            return
        if find_meeting({self.window: names.get(self.window, "")}, self.names):
            return  # Stay, even if another window matches too.
        window = find_meeting(names, self.names)
        if window == self.window:
            return
        self.window = window
        self.restart()

    def restart(self):
        """Start the capture again. OBS does that only if a setting changes, so flip the cursor."""
        if not self.follows:
            return
        target = {"type": WINDOW, "window": self.window} if self.window else {"type": APPLICATION}
        self.set(**target, show_cursor=not self.cursor)
        time.sleep(0.2)  # OBS merges changes that arrive together.
        self.set(show_cursor=self.cursor)
        time.sleep(1)
        if self.window and not self.still.on:
            with contextlib.suppress(OBSSDKRequestError):  # Nice to have. Record without it.
                self.still.add()
        elif not self.window and self.still.on:  # It would show around Zoom's smaller windows.
            self.still.remove()

    def advice(self):
        """What to do when there's no picture."""
        if self.window:
            return "No picture. Close Mission Control, or open Zoom's meeting window in its normal view."
        return "The picture is black. Leave full screen and go back to Zoom's desktop."

    def release(self):
        """After recording: put Zoom's window back, and leave OBS as the README sets it up."""
        self.parking.close()
        self.still.close()
        if self.follows:
            self.set(type=APPLICATION)


class Parking:
    """Keeps Zoom drawing while you can't see it.

    Zoom often stops drawing when its window isn't on a desktop that shows: behind a full-screen
    app, on another desktop, or in the Dock. So when that happens, move the window to an invisible
    display, where it always shows. When you click Zoom in the Dock, bring it back.
    """

    def __init__(self):
        self.display = None
        self.window = None
        self.home = None  # Where the window was before we moved it.
        self.unseen = 0  # How many looks in a row the window was out of sight.
        self.user = 0  # The app that you used last, other than Zoom.

    def open(self):
        mac.ask_for_control()
        self.display = mac.InvisibleDisplay()
        time.sleep(1)  # macOS needs a moment to arrange its displays.
        self.display.tuck_away()

    def tick(self, number):
        """Look where the meeting's window is, and move it if needed. Call this often."""
        if not self.display:
            return
        with contextlib.suppress(mac.MacError):  # The window closed, or Zoom is busy. Try again.
            if not self.window or self.window.number != number:
                self.forget()
                if not number:
                    return
                self.window = mac.Window(number)
            zoom, seen, frame = mac.window_info(number)
            app = mac.front_app()
            front = app == zoom
            if app and not front:
                self.user = app
            if seen:
                self.window.find()  # Get hold of it now. Once it's hidden, macOS may not show it to us.
            self.unseen = 0 if seen else self.unseen + 1
            if not seen and self.window.leave_minimal_view():
                self.park(front)
            elif self.display.holds(frame) and not self.window.is_minimized():
                if not self.home or front and mac.just_clicked():  # No home: macOS put it there.
                    self.bring_back(activate=front)
                elif front:  # Zoom did that by itself, for example to show a reminder.
                    mac.focus(self.user)
            elif self.unseen >= 2:  # Not only passing by, as when you swipe between desktops.
                self.park(front)

    def reach(self, number):
        """Before recording: get hold of the window, even if that means showing Zoom for a moment."""
        self.tick(number)
        if not self.window:
            return
        with contextlib.suppress(mac.MacError):
            self.window.find()
            return
        with contextlib.suppress(mac.MacError):
            mac.focus(mac.window_info(number)[0])
            time.sleep(1)  # Switching desktops.
            self.window.find()
        mac.focus(self.user)

    def park(self, front):
        full_screen = self.window.is_full_screen()
        if full_screen:
            self.window.leave_full_screen()  # This shows Zoom for a moment.
        frame, there = mac.window_info(self.window.number)[2], self.display.bounds()
        if not self.display.holds(frame):
            self.home = frame
        self.window.move(
            there.x, there.y + 30,  # Below the menu bar.
            min(frame.width, there.width), min(frame.height, there.height - 30),
        )
        if self.window.is_minimized():
            self.window.set("AXMinimized", mac.FALSE)
        self.window.set("AXHidden", mac.FALSE, self.window.app)  # You pressed Cmd+H.
        if front:  # Otherwise what you type goes to a window that you can't see.
            mac.focus(mac.finder())
        elif full_screen:
            mac.focus(self.user)
        self.unseen = 0

    def bring_back(self, activate):
        home = self.home or mac.Rect(60, 60, 1200, 750)
        self.window.move(home.x, home.y, home.width, home.height)
        self.window.move_siblings(self.display, home.x + 60, home.y + 60)
        for _ in range(3 if activate else 0):
            time.sleep(0.4)  # Switching desktops takes a moment, and can put another app in front.
            zoom, seen, _ = mac.window_info(self.window.number)
            if seen and mac.front_app() == zoom:
                break
            self.window.bring_to_front()

    def forget(self):
        if self.window:
            self.window.close()
        self.window = self.home = None
        self.unseen = 0

    def close(self):
        if self.display:
            with contextlib.suppress(mac.MacError):
                if self.window and self.display.holds(mac.window_info(self.window.number)[2]):
                    self.bring_back(activate=False)
            self.forget()
            self.display.close()
            self.display = None


class Still:
    """The last good picture, in a layer under the live one.

    While Mission Control is open, Zoom's picture shrinks or disappears. Then this layer goes on
    top, so the recording holds the last picture. After a second, film() makes it live again.
    """

    def __init__(self, client, source, settings):
        self.client = client
        self.source = source
        self.settings = settings
        self.folder = None
        self.on = self.on_top = False
        self.live = None  # The layer that films Mission Control.
        self.spot = None  # Where the window was at the last look.

    def add(self):
        """Put the layer in OBS's current scene, right under the source and in the same place."""
        self.remove()  # One may be left from a crash.
        scene = self.client.get_current_program_scene().current_program_scene_name
        items = self.client.get_scene_item_list(scene).scene_items
        item = next((item for item in items if item["sourceName"] == self.source), None)
        if item is None:
            return
        place = item["sceneItemTransform"]
        if place["boundsType"] == "OBS_BOUNDS_NONE":
            # A fixed scale suits only one window size. Fit any size into the whole video instead.
            video = self.client.get_video_settings()
            place = {
                "positionX": 0, "positionY": 0, "alignment": 5, "boundsAlignment": 0,
                "boundsType": "OBS_BOUNDS_SCALE_INNER",
                "boundsWidth": video.base_width, "boundsHeight": video.base_height,
            }
            self.client.set_scene_item_transform(scene, item["sceneItemId"], place)
        place = {
            key: value for key, value in place.items()
            if key in ("positionX", "positionY", "alignment") or key.startswith("bounds")
        }
        self.folder = self.folder or Path(tempfile.mkdtemp(prefix="zoomrec-"))  # Private to this user.
        settings = {"file": str(self.folder / "still.jpg")}
        layer = self.client.create_input(scene, STILL, "image_source", settings, True).scene_item_id
        self.client.set_scene_item_transform(scene, layer, place)
        self.client.set_scene_item_index(scene, layer, item["sceneItemIndex"])
        self.layer, self.index, self.place = (scene, layer), item["sceneItemIndex"], place
        self.on, self.on_top = True, False

    def look(self, window):
        """Like look(), but also keep the picture if it's good. OBS reloads the file by itself."""
        if not self.on:
            return look(self.client, self.source)
        new = self.folder / "new.jpg"
        request = {
            "sourceName": self.source, "imageFormat": "jpg", "imageFilePath": str(new), "imageWidth": 1280
        }
        with contextlib.suppress(OBSSDKRequestError):  # Nothing to save.
            self.client.send("SaveSourceScreenshot", request)
        pixels = look(self.client, self.source, 0.95)  # The whole window, not a shrunken one.
        if pixels and new.exists():  # Good after saving, so good while saving.
            new.replace(self.folder / "still.jpg")  # In one step, so OBS never reads half a file.
        if self.on_top == bool(pixels):
            self.on_top = not pixels
            with contextlib.suppress(OBSSDKRequestError):  # Someone removed the layer.
                self.client.set_scene_item_index(*self.layer, self.index + self.on_top)
        with contextlib.suppress(OBSSDKRequestError, mac.MacError):  # Then hold the last picture.
            self.film(window)
        return pixels

    def film(self, window):
        """Mission Control shows the live window, only smaller. So film the desktop, and zoom in on it."""
        _, seen, frame = mac.window_info(window)
        spot = (frame.x, frame.y, frame.width, frame.height)
        before, self.spot = self.spot, spot
        if not self.on_top or not seen or spot != before:
            if self.live:
                self.live = None
                self.client.remove_input(LIVE)
        elif not self.live:
            settings = {**self.settings, "type": APPLICATION}
            scene, (screen, scale) = self.layer[0], mac.main_display()
            self.live = self.client.create_input(scene, LIVE, "screen_capture", settings, False).scene_item_id
            self.client.set_input_mute(LIVE, True)  # The other source records the sound.
            self.client.set_scene_item_transform(scene, self.live, {
                **self.place,
                "cropLeft": round(frame.x * scale),
                "cropTop": round(frame.y * scale),
                "cropRight": round((screen.width - frame.x - frame.width) * scale),
                "cropBottom": round((screen.height - frame.y - frame.height) * scale),
            })
            self.client.set_scene_item_enabled(scene, self.live, True)

    def remove(self):
        self.on, self.live = False, None
        with contextlib.suppress(OBSSDKRequestError):
            self.client.remove_input(LIVE)
        with contextlib.suppress(OBSSDKRequestError):  # It isn't there.
            self.client.remove_input(STILL)
            time.sleep(0.5)  # OBS needs a moment before the name is free again.

    def close(self):
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)
        self.remove()


def find_meeting(names, wanted):
    """Return the ID of the first window whose name starts with one of the wanted names."""
    for start in wanted:
        for window, name in names.items():
            if name.startswith(start):
                return window
    return None


def start_recording(client, wait=10):
    """Start recording, and return only when OBS is really writing a file."""
    client.start_record()
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        status = client.get_record_status()
        if status.output_active and status.output_bytes > 0:
            return
        time.sleep(0.5)
    if client.get_record_status().output_active:
        stop_recording(client)
    raise RecorderError("OBS didn't start recording. Look for an error message in OBS.")


def stop_recording(client, wait=30):
    """Stop, wait for OBS to finish writing the file, and return its path."""
    path = client.stop_record().output_path
    deadline = time.monotonic() + wait
    while client.get_record_status().output_active:
        if time.monotonic() >= deadline:
            raise RecorderError(
                "Could not confirm that OBS finished recording. Check OBS."
            )
        time.sleep(0.2)

    return path


def notify(message):
    """Show a message as a Mac notification and in the Terminal."""
    if shutil.which("osascript"):
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "zoomrec"\nend run'
        subprocess.run(["osascript", "-e", script, message], check=False)
    print(f"\n{message}")


@contextlib.contextmanager
def stop_key(terminal):
    """While recording, Ctrl+E means stop. Ctrl+C, Z, \\ and S do nothing, so a slip can't hurt."""
    if not os.isatty(terminal):
        yield
        return
    saved = termios.tcgetattr(terminal)
    changed = termios.tcgetattr(terminal)
    changed[0] &= ~termios.IXON  # Ctrl+S would freeze the script.
    changed[3] &= ~termios.ECHO  # Don't show typed keys on top of the timer.
    changed[6][termios.VINTR] = STOP_KEY
    changed[6][termios.VSUSP] = changed[6][termios.VQUIT] = b"\xff"  # Means "no key".
    termios.tcsetattr(terminal, termios.TCSANOW, changed)
    try:
        yield
    finally:
        with contextlib.suppress(termios.error):  # The Terminal window may be gone.
            termios.tcsetattr(terminal, termios.TCSAFLUSH, saved)


def watch(client, camera, sound, seconds, stop):
    """Wait until time is up or stop is set. Return False if OBS stopped by itself."""
    start = followed = time.monotonic()
    picture = Alarm(NO_PICTURE_LIMIT, start)
    sight = Alarm(NO_PICTURE_LIMIT, start)
    moved = start  # When the picture last changed.
    last = b""  # The previous look. None means that there was no picture.
    back = None  # When the picture came back, until it moves.
    while not stop.is_set() and (elapsed := time.monotonic() - start) < seconds:
        if not client.get_record_status().output_active:
            return False
        camera.parking.tick(camera.window)
        pixels = camera.still.look(camera.window)
        now = time.monotonic()
        if pixels or camera.still.live:
            picture.fine(now)
        if not camera.is_out_of_sight():
            sight.fine(now)
        if pixels and pixels != last:
            moved = now
            back = now if last is None else None
        elif pixels and back and now - back >= FROZEN_LIMIT:
            camera.restart()  # Zoom can stay frozen after Mission Control. This wakes it up.
            back = None
        last = pixels
        # A moving picture means that this is still the right window.
        quiet_since = max(followed, moved) if camera.window else followed
        if now - quiet_since >= FOLLOW_EVERY:
            with contextlib.suppress(OBSSDKRequestError):  # Try again later.
                camera.follow()
            followed = now
        if picture.should_warn(now):
            notify(camera.advice())
        elif sight.should_warn(now):
            notify("Zoom's window is hidden, so its picture may freeze. Click Zoom in the Dock.")
        if sound.should_warn(time.monotonic()):
            notify(f"No sound for {sound.limit} seconds. Check Zoom and OBS.")
        if sys.stdout.isatty():
            print(f"\rRecording {clock(elapsed)} of {clock(seconds)}", end="", flush=True)
        stop.wait(0.1 if camera.still.live else 0.5)  # Notice quickly that Mission Control closes.
    return True


def record(minutes, source, silence, windows):
    settings = read_settings()
    client = connect(settings)
    check_obs(client, source)

    if shutil.which("caffeinate"):  # Keep the Mac awake until this script ends.
        subprocess.Popen(["caffeinate", "-d", "-i", "-w", str(os.getpid())])

    sound = Alarm(silence, time.monotonic())

    def on_input_volume_meters(data):  # The library finds this function by its name.
        if loudest_peak(data.inputs, source) > QUIET:
            sound.fine(time.monotonic())

    events = obs.EventClient(**settings, subs=obs.Subs.INPUTVOLUMEMETERS)
    events.callback.register(on_input_volume_meters)

    # From here on, the stop key or closing the Terminal window means "stop and save".
    stop = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, lambda *_: stop.set())

    camera = Camera(client, source, windows)
    with stop_key(sys.stdin.fileno()):
        try:
            camera.aim()
            start_recording(client)
            print(f"Recording for {minutes} min. Press Ctrl+E to stop early.")
            if not watch(client, camera, sound, minutes * 60, stop):
                notify("OBS stopped recording early. Check its Output Timer and free disk space.")
                return 1
            notify(f"Saved to {stop_recording(client)}")
            return 0
        finally:
            with contextlib.suppress(*CONNECTION_ERRORS):  # OBS may be gone.
                camera.release()


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main():
    parser = argparse.ArgumentParser(prog="zoomrec", description=__doc__.splitlines()[0])
    parser.add_argument("minutes", type=positive, help="how long to record")
    parser.add_argument("--source", default="macOS Screen Capture", help="OBS source to record")
    parser.add_argument("--silence", type=positive, default=60, help="seconds of silence before a warning")
    parser.add_argument("--window", help="the window to record, if zoomrec can't find the meeting by itself")
    args = parser.parse_args()
    windows = (args.window,) if args.window else MEETING_WINDOWS

    try:
        return record(args.minutes, args.source, args.silence, windows)
    except KeyboardInterrupt:
        return 130
    except RecorderError as error:
        print(f"Error: {error}", file=sys.stderr)
    except CONNECTION_ERRORS as error:
        notify(f"Lost contact with OBS, so check whether it's still recording. ({error})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
