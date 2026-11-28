"""Windows system EQ as a virtual device: the GUI edits it like a DAC, Equalizer APO applies it.

`ApoDevice` mirrors the interface the GUI uses for a DAC driver (see `DemoDevice` in dsp_control.py).
Its state lives in Equalizer APO's config folder: one `dsp-control-<id>.txt` per playback device plus
a managed block in `config.txt` (see `system_eq.py`). Equalizer APO reloads its config when the files
change, so a write is audible within a moment.

An EQ that is completely flat (all gains 0, no pre-gain) is stored as "disabled": the target is removed
from `config.txt` and its profile file is deleted.
"""

from __future__ import annotations

from typing import ClassVar

import moondrop_position as dac
import system_eq
from dac_transport import HidError
from device_specs import get_device_spec

MODEL_ID = "windows-system-eq"
TARGET_PREFIX = "apo:"
FLAT_PREAMP = 0.0


def is_apo_target(target) -> bool:
    return isinstance(target, str) and target.startswith(TARGET_PREFIX)


def _flat(bands: list[dict], preamp: float) -> bool:
    return preamp == FLAT_PREAMP and all(
        band["type"] in ("PK", "LSQ", "HSQ") and abs(band["gain"]) < 1e-9 for band in bands
    )


class ApoDevice:
    """One Equalizer APO target (a playback device, or all devices)."""

    model_id = MODEL_ID
    experimental = False
    custom_slot = dac.CUSTOM_SLOT
    factory_slot = None
    slot_names: ClassVar[dict[int, str]] = {dac.CUSTOM_SLOT: "Custom"}
    reconnect_on_save = False

    def __init__(self, install: system_eq.ApoInstall, target_id: str, label: str):
        self.install = install
        self.target_id = target_id
        self.label = label
        self.spec = get_device_spec(MODEL_ID)
        self.path = TARGET_PREFIX + target_id
        self.model_name = f"{self.spec.display_name} · {label}" if label else self.spec.display_name
        self.band_count = self.spec.dsp.band_count
        self.sample_rate_hz = self.spec.dsp.sample_rate_hz
        self.active_slot = self.custom_slot
        self._dirty = False
        self.bands, self.coefficients, self._preamp = self._load()

    # --- state -------------------------------------------------------------------------------

    def _defaults(self) -> list[dict]:
        return [dac.quantized_band(band) for band in self.spec.default_custom_bands()]

    def _coefficients(self, band: dict) -> bytes:
        return dac.biquad_coefficients(
            dac.TYPE_TO_CODE[band["type"]], band["freq"], band["gain"], band["q"], for_write=True
        )

    def _load(self) -> tuple[list[dict], list[bytes], float]:
        bands = self._defaults()
        preamp = 0.0
        try:
            text = system_eq.read_profile_text(self.install, self.target_id)
        except OSError as exc:
            raise HidError(f"Nie można odczytać konfiguracji Equalizer APO: {exc}") from exc
        if text:
            try:
                parsed, file_preamp = dac.parse_eqapo_text(
                    text, source_name=str(self.install.target_file(self.target_id))
                )
            except SystemExit:
                parsed, file_preamp = [], None
            for index, band in enumerate(parsed[: self.band_count]):
                bands[index] = dac.quantized_band({**band, "band": index + 1})
            if file_preamp is not None:
                preamp = round(file_preamp * 256) / 256
        return bands, [self._coefficients(band) for band in bands], preamp

    def _flush(self) -> None:
        if not self._dirty:
            return
        try:
            if _flat(self.bands, self._preamp):
                system_eq.disable(self.install, self.target_id)
            else:
                header = f"# DSP Control profile for {self.label or self.target_id}\n"
                text = header + dac.format_eqapo(self.bands, self._preamp, exact=True)
                system_eq.enable(self.install, self.target_id, self.label, text)
        except (OSError, system_eq.SystemEqError) as exc:
            raise HidError(str(exc)) from exc
        self._dirty = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_exc):
        if exc_type is None:
            self._flush()

    # --- DAC driver interface ----------------------------------------------------------------

    def version(self):
        return "apo"

    def slot(self):
        return self.active_slot

    def set_slot(self, slot, *, legacy=False):
        self.active_slot = slot

    def preamp(self):
        return self._preamp

    def set_preamp(self, db, *, legacy=True):
        self._preamp = round(db * 256) / 256
        self._dirty = True

    def global_gain(self):
        raise HidError("Systemowy EQ nie ma Global Gain.")

    def mic_gain_raw(self):
        raise HidError("Systemowy EQ nie ma Mic Gain.")

    def read_band(self, index, *, include_coefficients=False):
        band = dict(self.bands[index])
        return {**band, "coefficients": self.coefficients[index]} if include_coefficients else band

    def read_eq(self, bands, *, include_coefficients=False):
        return [self.read_band(index, include_coefficients=include_coefficients) for index in range(bands)]

    def write_band(self, index, freq, gain, q, ftype, _slot, *, coefficients=None):
        band = dac.quantized_band({"band": index + 1, "freq": freq, "gain": gain, "q": q, "type": ftype})
        self.bands[index] = band
        self.coefficients[index] = self._coefficients(band) if coefficients is None else coefficients
        self._dirty = True

    def latch_band(self, _index):
        pass

    def save(self):
        self._dirty = True
        self._flush()


def apo_targets() -> list[tuple[str, str]]:
    """(target id, label) for every playback device Equalizer APO could process, plus 'all devices'."""
    if system_eq.find_install() is None:
        return []
    targets = [(device.target_id, device.label) for device in system_eq.list_render_devices()]
    return [(system_eq.ALL_TARGET, "all devices"), *targets]


def open_apo(target: str, install: system_eq.ApoInstall | None = None) -> ApoDevice:
    install = install or system_eq.find_install()
    if install is None:
        raise HidError("Nie znaleziono Equalizer APO.")
    target_id = target[len(TARGET_PREFIX) :]
    if target_id == system_eq.ALL_TARGET:
        label = "all devices"
    else:
        label = next(
            (d.label for d in system_eq.list_render_devices(include_inactive=True) if d.target_id == target_id), ""
        )
    return ApoDevice(install, target_id, label)
