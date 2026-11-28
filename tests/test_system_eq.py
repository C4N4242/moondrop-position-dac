import sys

import pytest

import apo_device
import dsp_control as gui
import moondrop_position as dac
import system_eq as eq

USER_CONFIG = "Include: C:/Users/me/EQ/off.txt\n"
GUID_A = "12b0f658-56df-4910-997d-5a0e81bf771a"
GUID_B = "aaaaaaaa-0000-0000-0000-000000000000"


def eight_bands(**overrides):
    bands = [
        {"band": 1, "freq": 105, "gain": 4.0, "q": 0.7109375, "type": "LSQ"},
        {"band": 2, "freq": 1000, "gain": -3.0, "q": 1.5, "type": "PK"},
        {"band": 3, "freq": 8000, "gain": 2.5, "q": 0.7109375, "type": "HSQ"},
        {"band": 4, "freq": 18000, "gain": 0.0, "q": 0.7109375, "type": "LP"},
    ]
    for index in range(5, 9):
        bands.append({"band": index, "freq": 1000 * index, "gain": 0.0, "q": 1.0, "type": "PK"})
    return [{**band, **overrides} for band in bands]


@pytest.fixture
def install(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.txt").write_text(USER_CONFIG, encoding="utf-8")
    found = eq.find_install(tmp_path)
    assert found is not None
    return found


@pytest.fixture
def open_target(install):
    return lambda target: apo_device.open_apo(target, install)


def test_find_install_requires_config_dir(tmp_path):
    assert eq.find_install(tmp_path) is None


def test_shelves_and_pass_filters_survive_apo_export_roundtrip():
    text = dac.format_eqapo(eight_bands()[:4], -4.5)
    assert "LSC Fc 105.0 Hz Gain 4.00 dB" in text
    assert "HSC Fc 8000.0 Hz Gain 2.50 dB" in text
    assert "LPQ Fc 18000.0 Hz Q 0.711" in text
    parsed, preamp = dac.parse_eqapo_text(text)
    assert preamp == -4.5
    assert [(b["type"], b["freq"], b["gain"]) for b in parsed] == [
        ("LSQ", 105.0, 4.0),
        ("PK", 1000.0, -3.0),
        ("HSQ", 8000.0, 2.5),
        ("LP", 18000.0, 0.0),
    ]


def test_enable_keeps_user_lines_backs_up_and_scopes_by_device(install):
    eq.enable(install, GUID_A, "Speakers (Focusrite)", "Preamp: -3 dB\n")
    config = install.main_config.read_text(encoding="utf-8")
    assert config.startswith(USER_CONFIG.strip())
    assert f"Device: {{{GUID_A}}}\nInclude: dsp-control-{GUID_A}.txt\nDevice: all" in config
    assert config.rstrip().endswith(eq.BLOCK_END)
    assert (install.config_dir / eq.BACKUP_FILE).read_text(encoding="utf-8") == USER_CONFIG
    assert [e.target_id for e in eq.enabled_entries(install)] == [GUID_A]
    assert eq.read_profile_text(install, GUID_A) == "Preamp: -3 dB\n"


def test_multiple_targets_coexist_and_all_devices_comes_first(install):
    eq.enable(install, GUID_A, "A", "x\n")
    eq.enable(install, eq.ALL_TARGET, "all devices", "y\n")
    eq.enable(install, GUID_B, "B", "z\n")
    config = install.main_config.read_text(encoding="utf-8")
    assert config.count(eq.BLOCK_BEGIN) == 1
    assert [e.target_id for e in eq.enabled_entries(install)] == [eq.ALL_TARGET, GUID_A, GUID_B]
    assert "Device: all\nInclude: dsp-control-all.txt" in config
    assert (install.config_dir / eq.BACKUP_FILE).read_text(encoding="utf-8") == USER_CONFIG


def test_disable_restores_user_config_exactly(install):
    eq.enable(install, GUID_A, "A", "x\n")
    assert eq.disable(install, GUID_A) is True
    assert install.main_config.read_text(encoding="utf-8") == USER_CONFIG
    assert not install.target_file(GUID_A).exists()
    assert eq.disable(install, GUID_A) is False


def test_disabled_target_ignores_a_leftover_file(install):
    install.target_file(GUID_A).write_text("Preamp: -9 dB\n", encoding="utf-8")
    assert eq.read_profile_text(install, GUID_A) is None


# --- the virtual device used through the app's own code paths ------------------------------------


def test_apply_profile_through_the_gui_code_path_and_reread(install, open_target):
    target = apo_device.TARGET_PREFIX + GUID_A
    profile = gui.Profile("t", dac.CUSTOM_SLOT, eight_bands(), -3.0, model_id=apo_device.MODEL_ID)
    state = gui.apply_profile(open_target, target, profile)
    assert state.model_id == apo_device.MODEL_ID
    assert profile.matches(state)
    text = install.target_file(GUID_A).read_text(encoding="utf-8")
    assert "Preamp: -3.0000 dB" in text and "LSC Fc 105.0 Hz Gain 4.0000 dB" in text
    assert eq.is_enabled(install, GUID_A)
    again = gui.poll_devices(lambda: [gui.DeviceChoice(target, "x")], open_target, target)[1]
    assert again is not None and profile.matches(again)  # survives re-opening from the file


def test_fractional_values_survive_the_file_roundtrip(install, open_target):
    target = apo_device.TARGET_PREFIX + GUID_A
    bands = eight_bands()
    bands[1].update(gain=-2.6484375, q=1.31640625)
    profile = gui.Profile("t", dac.CUSTOM_SLOT, bands, -2.6484375, model_id=apo_device.MODEL_ID)
    gui.apply_profile(open_target, target, profile)
    with open_target(target) as dev:
        assert dev.read_band(1)["gain"] == -2.6484375
        assert dev.read_band(1)["q"] == 1.31640625
        assert dev.preamp() == -2.6484375


def test_flat_eq_disables_the_target(install, open_target):
    target = apo_device.TARGET_PREFIX + GUID_A
    gui.apply_profile(open_target, target, gui.Profile("t", dac.CUSTOM_SLOT, eight_bands(), -3.0))
    flat = gui.Profile("flat", dac.CUSTOM_SLOT, eight_bands(gain=0.0, type="PK"), 0.0)
    gui.apply_profile(open_target, target, flat)
    assert not eq.is_enabled(install, GUID_A)
    assert install.main_config.read_text(encoding="utf-8") == USER_CONFIG


def test_live_preview_writes_without_persisting_semantics_and_restores(install, open_target):
    target = apo_device.TARGET_PREFIX + GUID_A
    snapshot = gui.begin_live_eq(open_target, target)
    preview = gui.Profile("p", dac.CUSTOM_SLOT, eight_bands(), -2.0)
    gui.listen_live_eq(open_target, snapshot, preview, snapshot.custom, snapshot.preamp)
    assert eq.is_enabled(install, GUID_A)
    gui.end_live_eq(open_target, snapshot, preview)
    assert not eq.is_enabled(install, GUID_A)  # restored to the previous (flat) state


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows registry")
def test_lists_windows_playback_devices():
    devices = eq.list_render_devices(include_inactive=True)
    assert all(d.guid.startswith("{") and d.target_id for d in devices)
