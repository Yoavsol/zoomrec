import base64
import json
import os
import termios
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import zoomrec
from zoomrec import Alarm, Camera, RecorderError, clock, look, loudest_peak, read_settings


def test_warns_once_per_loss():
    alarm = Alarm(limit=60, now=0)
    assert not alarm.should_warn(now=59)
    assert alarm.should_warn(now=60)
    assert not alarm.should_warn(now=61)

    alarm.fine(now=70)
    assert not alarm.should_warn(now=129)
    assert alarm.should_warn(now=130)


@pytest.mark.parametrize(
    "solid_rows, expected",
    [(0, False), (1, False), (4, True), (36, True)],  # 1 row is the Mac's menu bar alone.
)
def test_a_black_window_is_a_picture_but_an_empty_one_is_not(solid_rows, expected):
    solid_black, transparent = b"\0\0\0\xff", b"\0\0\0\0"
    pixels = solid_black * 64 * solid_rows + transparent * 64 * (36 - solid_rows)
    tiff = b"II*\0" + b"\0" * 4 + pixels + b"the TIFF's tags"
    client = Mock()
    client.get_source_screenshot.return_value.image_data = (
        "data:image/tiff;base64," + base64.b64encode(tiff).decode()
    )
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
    monkeypatch.setattr(zoomrec, "is_put_away", lambda app_id, title: False)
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


def test_the_held_picture_is_never_an_empty_one(monkeypatch, tmp_path):
    camera = Camera(fake_obs(ZOOM_WINDOWS), "Zoom")
    still = camera.still
    still.on, still.folder = True, tmp_path

    def save(request, data):
        Path(data["imageFilePath"]).write_text(picture)

    still.client.send.side_effect = save
    for picture, seen in [("meeting", b"pixels"), ("empty", None)]:
        monkeypatch.setattr(zoomrec, "look", lambda client, source: seen)
        assert still.look() == seen
    assert (tmp_path / "still.jpg").read_text() == "meeting"


def run_watch(monkeypatch, seconds, put_away=False, window=7):
    """Watch a recording that shows one letter per second, where "-" is no picture."""
    now, warnings = [0], []
    monkeypatch.setattr(zoomrec.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(zoomrec, "notify", warnings.append)
    camera = Mock(window=window)
    camera.still.look.side_effect = lambda: None if seconds[now[0]] == "-" else seconds[now[0]]
    camera.is_put_away.return_value = put_away
    camera.advice.return_value = "No picture"
    stop = Mock()
    stop.is_set.return_value = False
    stop.wait.side_effect = lambda _: now.__setitem__(0, now[0] + 1)
    sound = Mock()
    sound.should_warn.return_value = False
    assert zoomrec.watch(Mock(), camera, sound, len(seconds), stop) is True
    return camera, warnings


@pytest.mark.parametrize(
    "seconds, put_away, expected",
    [
        ("A" * 60, False, []),  # A slide that nobody changes.
        ("A" * 60, None, []),  # The same, and macOS won't say if Zoom is minimized.
        ("A" * 60, True, ["Zoom is minimized"]),  # Once, not every 15 seconds.
        ("AB" + "-" * 58, False, ["No picture"]),
        ("AB" + "-" * 10 + "CD" * 24, False, []),  # A long look at Mission Control.
    ],
)
def test_warns_only_when_the_picture_is_really_lost(monkeypatch, seconds, put_away, expected):
    _, warnings = run_watch(monkeypatch, seconds, put_away)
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
    [("ABCD" * 10, 7, 0), ("A" * 40, 7, 2), ("ABCD" * 10, None, 3)],  # Moving, still, no meeting yet.
)
def test_looks_for_a_new_window_only_when_needed(monkeypatch, seconds, window, looks):
    camera, _ = run_watch(monkeypatch, seconds, window=window)
    assert camera.follow.call_count == looks


@pytest.mark.parametrize("put_away, message", [(True, "minimized or hidden"), (None, "Accessibility")])
def test_checks_for_a_minimized_zoom_before_recording(monkeypatch, capsys, put_away, message):
    monkeypatch.setattr(zoomrec, "is_put_away", lambda app_id, title: put_away)
    camera = Camera(fake_obs(ZOOM_WINDOWS), "Zoom")
    if put_away:
        with pytest.raises(RecorderError, match=message):
            camera.aim()
    else:
        camera.aim()
        assert message in capsys.readouterr().out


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
