import base64
import json
import os
import termios
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import zoomrec
from zoomrec import Alarm, Camera, RecorderError, clock, has_picture, loudest_peak, read_settings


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
    assert has_picture(client, "Zoom") is expected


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
    return client


def sent(client):
    return [call.args[1] for call in client.set_input_settings.call_args_list]


@pytest.fixture(autouse=True)
def zoom_is_open(monkeypatch):
    monkeypatch.setattr(zoomrec, "is_open", lambda app_id: True)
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
