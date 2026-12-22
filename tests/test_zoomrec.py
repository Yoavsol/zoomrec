import base64
import json
import os
import termios
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import zoomrec
import zoomrec_mac as mac
from zoomrec import Alarm, Camera, RecorderError, clock, look, loudest_peak, read_settings


def test_warns_once_per_loss():
    alarm = Alarm(limit=60, now=0)
    assert not alarm.should_warn(now=59)
    assert alarm.should_warn(now=60)
    assert not alarm.should_warn(now=61)

    alarm.fine(now=70)
    assert not alarm.should_warn(now=129)
    assert alarm.should_warn(now=130)


def screenshot(solid_rows):
    """What OBS sends for a black picture that fills this many of the 36 rows."""
    solid_black, transparent = b"\0\0\0\xff", b"\0\0\0\0"
    pixels = solid_black * 64 * solid_rows + transparent * 64 * (36 - solid_rows)
    tiff = b"II*\0" + b"\0" * 4 + pixels + b"the TIFF's tags"
    return SimpleNamespace(image_data="data:image/tiff;base64," + base64.b64encode(tiff).decode())


@pytest.mark.parametrize(
    "solid_rows, expected",
    [(0, False), (1, False), (4, True), (36, True)],  # 1 row is the Mac's menu bar alone.
)
def test_a_black_window_is_a_picture_but_an_empty_one_is_not(solid_rows, expected):
    client = Mock()
    client.get_source_screenshot.return_value = screenshot(solid_rows)
    assert (look(client, "Zoom") is not None) is expected


def test_loudest_peak_uses_only_the_chosen_source():
    inputs = [
        {"inputName": "Mic/Aux", "inputLevelsMul": [[0.9, 0.9, 0.9]]},
        {"inputName": "Zoom", "inputLevelsMul": [[0.1, 0.2, 0.2], [0.1, 0.3, 0.3]]},
    ]
    assert loudest_peak(inputs, "Zoom") == 0.3
    assert loudest_peak(inputs, "Missing") == 0.0
    assert loudest_peak([{"inputName": "Zoom", "inputLevelsMul": []}], "Zoom") == 0.0


def test_clock():
    assert clock(0) == "0:00:00"
    assert clock(6000) == "1:40:00"


def test_settings_come_from_the_obs_file(tmp_path):
    path = tmp_path / "config.json"
    config = {"server_enabled": True, "auth_required": True, "server_port": 4460, "server_password": "test"}
    path.write_text(json.dumps(config))
    settings = read_settings(path)
    assert (settings["port"], settings["password"]) == (4460, "test")


@pytest.mark.parametrize("content", [None, '{"server_enabled": false}'])
def test_explains_when_the_server_is_off(tmp_path, content):
    path = tmp_path / "config.json"
    if content:
        path.write_text(content)
    with pytest.raises(RecorderError, match="WebSocket server is off"):
        read_settings(path)


def test_mutes_every_microphone():
    client = Mock()
    client.get_record_status.return_value.output_active = False
    client.get_input_list.return_value.inputs = [{"inputName": "Zoom"}]
    client.get_special_inputs.return_value = SimpleNamespace(mic1="A", mic2=None, mic3="B", mic4="C")
    muted = {"Zoom": False, "A": False, "B": True, "C": False}
    client.get_input_mute.side_effect = lambda name: SimpleNamespace(input_muted=muted[name])
    zoomrec.check_obs(client, "Zoom")
    assert [call.args for call in client.set_input_mute.call_args_list] == [("A", True), ("C", True)]


ZOOM_WINDOWS = {
    0: " ",
    7: "[Google Chrome] Zoom Meeting notes",
    8: "[Terminal] zoomrec 5 --window Zoom Meeting",
    9: "[Zoom] Zoom Workplace",
    10: "[Zoom] Zoom Meeting  40-minutes",
}


def fake_obs(windows, **settings):
    """An OBS whose source is set up like in the README, unless settings say otherwise."""
    client = Mock()
    client.get_input_settings.return_value.input_settings = {
        "type": 2, "application": "us.zoom.xos", "show_cursor": True, **settings
    }
    client.get_input_properties_list_property_items.side_effect = lambda source, name: SimpleNamespace(
        property_items=[{"itemValue": number, "itemName": title} for number, title in windows.items()]
    )
    client.get_scene_item_list.return_value.scene_items = []
    return client


def sent(client):
    return [call.args[1] for call in client.set_input_settings.call_args_list]


@pytest.fixture(autouse=True)
def zoom_is_open(monkeypatch):
    monkeypatch.setattr(zoomrec, "is_open", lambda app_id: True)
    monkeypatch.setattr(zoomrec.Parking, "open", lambda self: None)  # Don't touch the real screen.
    monkeypatch.setattr(zoomrec.time, "sleep", lambda seconds: None)


def test_records_the_meeting_window_and_no_other():
    client = fake_obs(ZOOM_WINDOWS)
    Camera(client, "Zoom").aim()
    assert sent(client) == [
        {"show_hidden_windows": True},
        {"type": 1, "window": 10, "show_cursor": False},
        {"show_cursor": True},  # Back to how it was.
    ]


def test_another_window_can_be_chosen():
    client = fake_obs(ZOOM_WINDOWS)
    camera = Camera(client, "Zoom", ("[Zoom] Zoom Work",))
    camera.aim()
    assert camera.window == 9


def test_records_all_of_zoom_if_the_meeting_is_not_found(capsys):
    client = fake_obs({9: "[Zoom] Zoom Workplace"})
    Camera(client, "Zoom").aim()
    assert sent(client)[1]["type"] == 2
    assert '--window "[Zoom] Zoom Workplace"' in capsys.readouterr().out


def test_follows_the_meeting_to_a_new_window():
    windows = dict(ZOOM_WINDOWS)
    client = fake_obs(windows)
    camera = Camera(client, "Zoom")
    camera.aim()
    before = len(sent(client))

    camera.follow()  # Nothing changed, so don't restart the capture: that drops some sound.
    assert len(sent(client)) == before

    windows[5] = "[Zoom] Zoom Meeting"  # A second match. Don't jump between the two.
    camera.follow()
    assert len(sent(client)) == before

    windows.clear()  # macOS didn't answer.
    camera.follow()
    assert len(sent(client)) == before

    windows.update({9: "[Zoom] Zoom Workplace", 11: "[Zoom] Zoom Meeting"})
    camera.follow()
    assert sent(client)[before] == {"type": 1, "window": 11, "show_cursor": False}


@pytest.mark.parametrize("settings", [{"type": 0}, {"type": 1, "application": ""}])
def test_leaves_a_custom_source_alone(settings):
    client = fake_obs(ZOOM_WINDOWS, **settings)
    camera = Camera(client, "Zoom")
    camera.aim()
    camera.follow()
    camera.release()
    assert sent(client) == []


def test_repairs_a_source_left_behind_by_a_crash():
    client = fake_obs(ZOOM_WINDOWS, type=1, window=3)
    Camera(client, "Zoom").aim()
    assert sent(client)[1]["window"] == 10


def test_refuses_when_zoom_is_closed(monkeypatch):
    monkeypatch.setattr(zoomrec, "is_open", lambda app_id: False)
    with pytest.raises(RecorderError, match="isn't open"):
        Camera(fake_obs(ZOOM_WINDOWS), "Zoom").aim()


@pytest.mark.parametrize("bounds, width", [("OBS_BOUNDS_SCALE_INNER", 900), ("OBS_BOUNDS_NONE", 1280)])
def test_the_held_picture_sits_right_under_zoom(bounds, width):
    client = fake_obs(ZOOM_WINDOWS)
    client.get_video_settings.return_value = SimpleNamespace(base_width=1280, base_height=720)
    client.create_input.return_value.scene_item_id = 5
    place = {"positionX": 0, "boundsType": bounds, "boundsWidth": 900, "sourceWidth": 2940}
    client.get_scene_item_list.return_value.scene_items = [
        {"sourceName": "Zoom", "sceneItemId": 1, "sceneItemIndex": 3, "sceneItemTransform": place}
    ]
    camera = Camera(client, "Zoom")
    camera.aim()
    _, layer, used = client.set_scene_item_transform.call_args.args
    assert (layer, used["boundsWidth"], "sourceWidth" in used) == (5, width, False)
    assert client.set_scene_item_index.call_args.args[1:] == (5, 3)
    camera.release()
    assert not camera.still.folder.exists()


@pytest.fixture
def still(monkeypatch, tmp_path):
    still = zoomrec.Still(Mock(), "Zoom", {})
    still.on, still.folder, still.layer, still.index, still.place = True, tmp_path, ("Scene", 5), 3, {"positionX": 7}
    monkeypatch.setattr(mac, "window_info", lambda number: (ZOOM, False, FakeWindow.HOME))
    return still


def test_mission_control_shows_the_last_whole_picture(still, tmp_path):

    def save(request, data):
        Path(data["imageFilePath"]).write_text(picture)

    still.client.send.side_effect = save
    for picture, rows in [("whole", 36), ("shrunken", 32), ("nearly gone", 3), ("empty", 0)]:
        still.client.get_source_screenshot.return_value = screenshot(rows)
        assert bool(still.look(7)) is (rows == 36)
    assert (tmp_path / "still.jpg").read_text() == "whole"
    still.client.set_scene_item_index.assert_called_once_with("Scene", 5, 4)  # Over the live one.

    picture = "whole again"
    still.client.get_source_screenshot.return_value = screenshot(36)
    still.look(7)
    still.client.set_scene_item_index.assert_called_with("Scene", 5, 3)


def test_a_longer_mission_control_is_live(still, monkeypatch):
    obs = still.client
    obs.create_input.return_value.scene_item_id = 9
    obs.get_source_screenshot.return_value = screenshot(3)
    monkeypatch.setattr(mac, "main_display", lambda: (mac.Rect(0, 0, 1470, 956), 2.0))
    frame = mac.Rect(900, 400, 500, 300)
    monkeypatch.setattr(mac, "window_info", lambda number: (ZOOM, True, frame))
    still.look(7)
    frame = mac.Rect(700, 380, 740, 420)
    still.look(7)
    obs.create_input.assert_not_called()  # The window is still moving to its place.
    still.look(7)
    obs.set_input_mute.assert_called_once_with(zoomrec.LIVE, True)
    crop = obs.set_scene_item_transform.call_args.args[2]
    assert crop == {"positionX": 7, "cropLeft": 1400, "cropTop": 760, "cropRight": 60, "cropBottom": 312}
    obs.set_scene_item_enabled.assert_called_once_with("Scene", 9, True)

    obs.get_source_screenshot.return_value = screenshot(36)  # You closed Mission Control.
    still.look(7)
    obs.remove_input.assert_called_once_with(zoomrec.LIVE)


def run_watch(monkeypatch, seconds, hidden=False, window=7):
    """Watch a recording that shows one letter per second. "-" is no picture, "+" is Mission Control, live."""
    now, warnings = [0], []
    monkeypatch.setattr(zoomrec.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(zoomrec, "notify", warnings.append)
    camera = Mock(window=window)

    def look(window):
        letter = seconds[now[0]]
        camera.still.live = letter == "+"
        return None if letter in "-+" else letter

    camera.still.look.side_effect = look
    camera.is_out_of_sight.return_value = hidden
    camera.advice.return_value = "No picture"
    stop = Mock()
    stop.is_set.return_value = False
    stop.wait.side_effect = lambda _: now.__setitem__(0, now[0] + 1)
    sound = Mock()
    sound.should_warn.return_value = False
    assert zoomrec.watch(Mock(), camera, sound, len(seconds), stop) is True
    return camera, warnings


@pytest.mark.parametrize(
    "seconds, hidden, expected",
    [
        ("A" * 60, False, []),  # A slide that nobody changes.
        ("A" * 60, True, ["Zoom's window is hidden"]),  # Once, not every 15 seconds.
        ("ABCD" * 15, True, ["Zoom's window is hidden"]),  # Moving now and then doesn't mean it's fine.
        ("AB" + "-" * 58, False, ["No picture"]),
        ("AB" + "-" * 10 + "CD" * 24, False, []),
        ("AB" + "-" + "+" * 57, False, []),  # A long look at Mission Control.
    ],
)
def test_warns_only_when_the_picture_is_really_lost(monkeypatch, seconds, hidden, expected):
    _, warnings = run_watch(monkeypatch, seconds, hidden)
    assert [text[: len(start)] for text, start in zip(warnings, expected)] == expected
    assert len(warnings) == len(expected)


@pytest.mark.parametrize(
    "seconds, restarts",
    [
        ("ABCDEFGHIJ", 0),  # Moving all the time.
        ("AAAAAAAAAA", 0),  # A slide that nobody changes. Restarting would only drop some sound.
        ("AB---CDEFG", 0),  # Mission Control, and Zoom moves again by itself.
        ("AB---BBBBB", 1),  # Mission Control, and Zoom stays frozen. One restart is enough.
    ],
)
def test_wakes_zoom_only_if_it_froze(monkeypatch, seconds, restarts):
    camera, _ = run_watch(monkeypatch, seconds)
    assert camera.restart.call_count == restarts


@pytest.mark.parametrize(
    "seconds, window, looks",
    [("ABCD" * 10, 7, 0), ("A" * 40, 7, 3), ("ABCD" * 10, None, 3)],  # Moving, still, no meeting yet.
)
def test_looks_for_a_new_window_only_when_needed(monkeypatch, seconds, window, looks):
    camera, _ = run_watch(monkeypatch, seconds, window=window)
    assert camera.follow.call_count == looks


class FakeWindow:
    """Zoom's window on a Mac whose real display is 1470 wide. The invisible one is to its right."""

    HOME = mac.Rect(0, 33, 1470, 848)

    def __init__(self, number=7):
        self.number, self.frame, self.app = number, self.HOME, "Zoom"
        self.seen = self.front = True
        self.clicked = self.minimized = self.full_screen = self.minimal_view = self.hidden = False
        self.activated = 0
        self.focused = []  # The apps that zoomrec gave the keyboard to.
        self.found = False
        self.home_is_main = False

    def find(self):
        if not self.found and self.home_is_main and not self.seen:
            raise mac.MacError("couldn't reach the window")
        self.found = True

    def is_minimized(self):
        return self.minimized

    def is_full_screen(self):
        self.find()
        return self.full_screen

    def leave_full_screen(self):
        self.full_screen = False

    def leave_minimal_view(self):
        was, self.minimal_view = self.minimal_view, False
        return was

    def set(self, name, value, element=None):
        if name == "AXHidden":
            assert element == self.app
            self.hidden = False
        else:
            self.minimized = False

    def move(self, *frame):
        self.frame, self.seen = mac.Rect(*frame), True

    def move_siblings(self, display, x, y):
        pass

    def bring_to_front(self):
        self.activated += 1

    def close(self):
        pass


ZOOM, YOURS, FINDER = 1, 2, 3  # Apps.


@pytest.fixture
def zoom(monkeypatch):
    window = FakeWindow()

    def focus(app):
        window.focused.append(app)
        window.front = app == ZOOM
        window.seen = window.seen or window.front

    monkeypatch.setattr(mac, "Window", lambda number: setattr(window, "number", number) or window)
    monkeypatch.setattr(mac, "window_info", lambda number: (ZOOM, window.seen, window.frame))
    monkeypatch.setattr(mac, "front_app", lambda: ZOOM if window.front else YOURS)
    monkeypatch.setattr(mac, "just_clicked", lambda: window.clicked)
    monkeypatch.setattr(mac, "finder", lambda: FINDER)
    monkeypatch.setattr(mac, "focus", focus)
    return window


@pytest.fixture
def parking(zoom):
    parking = zoomrec.Parking()
    parking.display = Mock()
    parking.display.bounds.return_value = mac.Rect(1470, 956, 1920, 1080)
    parking.display.holds.side_effect = lambda frame: frame.x >= 1470
    parking.tick(7)
    return parking


def test_zoom_is_parked_when_you_leave_it_and_comes_back_when_you_click_it(parking, zoom):
    zoom.front = zoom.seen = False  # You went to a full-screen app.
    parking.tick(7)
    assert zoom.frame is zoom.HOME  # Maybe you're only passing by.
    parking.tick(7)
    assert (zoom.frame.x, zoom.frame.width) == (1470, 1470)

    for _ in range(5):
        parking.tick(7)
    assert zoom.frame.x == 1470
    zoom.front = True  # Zoom did this by itself, to show a reminder.
    parking.tick(7)
    assert (zoom.frame.x, zoom.focused) == (1470, [YOURS])
    zoom.front = zoom.clicked = True  # You clicked it in the Dock.
    parking.tick(7)
    assert zoom.frame.x == 0


def test_two_windows_of_the_same_size_are_told_apart(monkeypatch):
    monkeypatch.setattr(mac, "cf", Mock())
    window = object.__new__(mac.Window)
    window.number, window.element = 7, None
    window.siblings = lambda: ["home window", "meeting"]
    window.number_of = {"home window": 9, "meeting": 7}.get
    assert window.find() == "meeting"


def test_zoom_is_parked_even_if_its_home_window_is_the_main_one(parking, zoom):
    zoom.home_is_main = True  # The handle was taken while the meeting was visible.
    zoom.front = zoom.seen = False
    parking.tick(7)
    parking.tick(7)
    assert zoom.frame.x == 1470


@pytest.mark.parametrize("home_is_main, focused", [(True, [ZOOM, YOURS]), (False, [])])
def test_starting_from_a_full_screen_terminal(parking, zoom, home_is_main, focused):
    zoom.home_is_main, zoom.seen, zoom.front, zoom.found = home_is_main, False, False, False
    parking.forget()
    parking.reach(7)
    assert zoom.found
    assert zoom.focused == focused


def test_zoom_stays_when_other_windows_only_cover_it(parking, zoom):
    zoom.front = False
    for _ in range(5):
        parking.tick(7)
    assert zoom.frame is zoom.HOME


@pytest.mark.parametrize("way", ["minimal_view", "minimized", "hidden"])  # Yellow button, Dock, Cmd+H.
def test_zoom_is_parked_when_you_put_it_away_and_can_be_clicked_again(parking, zoom, way):
    setattr(zoom, way, True)
    zoom.seen = False  # Zoom is still the front app.
    parking.tick(7)
    parking.tick(7)
    assert not getattr(zoom, way) and zoom.focused == [FINDER] and zoom.frame.x == 1470
    zoom.front = zoom.clicked = True
    parking.tick(7)
    assert zoom.frame.x == 0


def test_leaving_zooms_own_full_screen_gives_you_back_your_app(parking, zoom):
    zoom.full_screen, zoom.front, zoom.seen = True, False, False
    parking.tick(7)
    parking.tick(7)
    assert zoom.frame.x == 1470
    assert zoom.focused == [YOURS]


@pytest.mark.parametrize("front", [True, False])
def test_a_window_that_macos_put_on_the_invisible_display_comes_back(parking, zoom, front):
    zoom.frame, zoom.front = mac.Rect(1500, 1000, 900, 600), front
    parking.tick(8)
    assert (zoom.frame.x, zoom.activated) == (60, 0)  # Without taking over your screen.


def test_parking_twice_keeps_the_way_home(parking, zoom):
    for _ in range(2):
        zoom.minimized, zoom.seen = True, False
        parking.tick(7)
        parking.tick(7)
    parking.close()
    assert zoom.frame.x == 0


def test_zoom_is_back_when_the_recording_ends(parking, zoom):
    zoom.front = zoom.seen = False
    parking.tick(7)
    parking.tick(7)
    display = parking.display
    parking.close()
    assert (zoom.frame.x, zoom.activated) == (0, 0)  # Without taking over your screen.
    display.close.assert_called_once()


def test_a_closed_window_or_a_busy_zoom_never_stops_the_recording(parking, monkeypatch):
    monkeypatch.setattr(mac, "window_info", Mock(side_effect=mac.MacError("the window is gone")))
    parking.tick(7)
    parking.close()


def test_records_without_the_invisible_display(monkeypatch, capsys):
    monkeypatch.setattr(zoomrec.Parking, "open", Mock(side_effect=mac.MacError("no such thing")))
    camera = Camera(fake_obs(ZOOM_WINDOWS), "Zoom")
    camera.aim()
    assert camera.window == 10
    assert "no such thing" in capsys.readouterr().out


def test_stop_recording_waits_for_obs(monkeypatch):
    monkeypatch.setattr(zoomrec.time, "sleep", lambda seconds: None)
    client = Mock()
    client.stop_record.return_value.output_path = "lecture.mkv"
    client.get_record_status.side_effect = [
        SimpleNamespace(output_active=True),
        SimpleNamespace(output_active=False),
    ]
    assert zoomrec.stop_recording(client) == "lecture.mkv"
    client.stop_record.assert_called_once()


def test_stop_recording_reports_timeout():
    client = Mock()
    client.stop_record.return_value.output_path = "lecture.mkv"
    client.get_record_status.return_value.output_active = True
    with pytest.raises(RecorderError, match="Could not confirm"):
        zoomrec.stop_recording(client, wait=0)


def test_stop_key_is_ctrl_e_only_while_recording():
    _, terminal = os.openpty()
    before = termios.tcgetattr(terminal)
    with zoomrec.stop_key(terminal):
        assert termios.tcgetattr(terminal)[6][termios.VINTR] == b"\x05"
    assert termios.tcgetattr(terminal) == before
