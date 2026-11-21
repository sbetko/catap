"""TapDescription wrapper behavior tests."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

import catap.bindings.tap_description as tap_description_module
from catap.bindings.device import AudioDeviceStream


def _make_audio_device_stream(**overrides: Any) -> AudioDeviceStream:
    """Build an AudioDeviceStream for tests, overriding any fields of interest."""
    defaults: dict[str, Any] = {
        "audio_object_id": 0,
        "device_uid": "",
        "device_name": "",
        "stream_index": 0,
        "direction": "output",
        "name": "",
        "num_channels": 2,
        "sample_rate": 48000.0,
        "bits_per_channel": 32,
        "is_float": True,
        "format_id": 0,
    }
    defaults.update(overrides)
    return AudioDeviceStream(**defaults)


class _FakeUUID:
    def UUIDString(self) -> str:
        return "fake-uuid"


class _FakeNSNumber:
    def __init__(self, value: int) -> None:
        self._value = value

    def unsignedIntValue(self) -> int:
        return self._value

    def integerValue(self) -> int:
        return self._value


class _FakeTapDescriptionObjC:
    def __init__(
        self,
        processes: list[int] | None = None,
        *,
        exclusive: bool = False,
        mono: bool = False,
        mixdown: bool = False,
        device_uid: str | None = None,
        stream: int | None = None,
    ) -> None:
        self._name = ""
        self._uuid = _FakeUUID()
        self._processes = list(processes or [])
        self._exclusive = exclusive
        self._mono = mono
        self._mixdown = mixdown
        self._private = False
        self._mute_behavior = tap_description_module.TapMuteBehavior.UNMUTED
        self._device_uid = device_uid
        self._stream = stream

    def name(self) -> str:
        return self._name

    def setName_(self, value: str) -> None:
        self._name = value

    def UUID(self) -> _FakeUUID:
        return self._uuid

    def processes(self) -> list[_FakeNSNumber]:
        return [_FakeNSNumber(process) for process in self._processes]

    def setProcesses_(self, value: list[int]) -> None:
        self._processes = list(value)

    def isExclusive(self) -> bool:
        return self._exclusive

    def setExclusive_(self, value: bool) -> None:
        self._exclusive = value

    def isMono(self) -> bool:
        return self._mono

    def setMono_(self, value: bool) -> None:
        self._mono = value

    def isMixdown(self) -> bool:
        return self._mixdown

    def setMixdown_(self, value: bool) -> None:
        self._mixdown = value

    def isPrivate(self) -> bool:
        return self._private

    def setPrivate_(self, value: bool) -> None:
        self._private = value

    def isMuted(self) -> int:
        return int(self._mute_behavior)

    def setMuteBehavior_(self, value: int) -> None:
        self._mute_behavior = tap_description_module.TapMuteBehavior(value)

    def deviceUID(self) -> str | None:
        return self._device_uid

    def setDeviceUID_(self, value: str | None) -> None:
        self._device_uid = value

    def stream(self) -> _FakeNSNumber | None:
        if self._stream is None:
            return None
        return _FakeNSNumber(self._stream)

    def setStream_(self, value: _FakeNSNumber | None) -> None:
        self._stream = value.integerValue() if value is not None else None


class _FakeTapDescriptionAllocator:
    _initializer_flags: ClassVar[dict[str, dict[str, Any]]] = {
        "initMonoMixdownOfProcesses_": {"mono": True, "mixdown": True},
        "initMonoGlobalTapButExcludeProcesses_": {
            "exclusive": True,
            "mono": True,
            "mixdown": True,
        },
    }

    def init(self) -> _FakeTapDescriptionObjC:
        return _FakeTapDescriptionObjC()

    def __getattr__(self, name: str) -> Any:
        if name in self._initializer_flags:

            def _initializer(processes: list[int]) -> _FakeTapDescriptionObjC:
                return _FakeTapDescriptionObjC(
                    processes, **self._initializer_flags[name]
                )

            return _initializer

        if name == "initWithProcesses_andDeviceUID_withStream_":

            def _initializer(
                processes: list[int], device_uid: str, stream: int
            ) -> _FakeTapDescriptionObjC:
                return _FakeTapDescriptionObjC(
                    processes,
                    device_uid=device_uid,
                    stream=stream,
                )

            return _initializer

        if name == "initExcludingProcesses_andDeviceUID_withStream_":

            def _initializer(
                processes: list[int], device_uid: str, stream: int
            ) -> _FakeTapDescriptionObjC:
                return _FakeTapDescriptionObjC(
                    processes,
                    exclusive=True,
                    device_uid=device_uid,
                    stream=stream,
                )

            return _initializer

        raise AttributeError(name)


class _FakeCATapDescription:
    @staticmethod
    def alloc() -> _FakeTapDescriptionAllocator:
        return _FakeTapDescriptionAllocator()


def _install_fake_tap_description(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        tap_description_module, "CATapDescription", _FakeCATapDescription
    )
    monkeypatch.setattr(
        tap_description_module, "_process_id_array", lambda processes: list(processes)
    )


def test_mono_factory_methods_configure_expected_flags(
    monkeypatch: Any,
) -> None:
    _install_fake_tap_description(monkeypatch)

    mono_tap = tap_description_module.TapDescription.mono_mixdown_of_processes([11, 12])
    global_mono_tap = tap_description_module.TapDescription.mono_global_tap_excluding(
        [21]
    )

    assert mono_tap.processes == [11, 12]
    assert mono_tap.is_mono is True
    assert mono_tap.is_mixdown is True
    assert mono_tap.is_exclusive is False

    assert global_mono_tap.processes == [21]
    assert global_mono_tap.is_mono is True
    assert global_mono_tap.is_mixdown is True
    assert global_mono_tap.is_exclusive is True


def test_mute_behavior_round_trips_muted_when_tapped(monkeypatch: Any) -> None:
    _install_fake_tap_description(monkeypatch)

    tap_description = tap_description_module.TapDescription()
    tap_description.mute_behavior = (
        tap_description_module.TapMuteBehavior.MUTED_WHEN_TAPPED
    )

    assert (
        tap_description.mute_behavior
        is tap_description_module.TapMuteBehavior.MUTED_WHEN_TAPPED
    )


def test_device_stream_factory_methods_support_discovered_streams(
    monkeypatch: Any,
) -> None:
    _install_fake_tap_description(monkeypatch)

    stream = _make_audio_device_stream(
        device_uid="BuiltInSpeakerDevice", stream_index=2
    )

    included = tap_description_module.TapDescription.of_processes_for_device_stream(
        [11, 12], stream
    )
    excluded = (
        tap_description_module.TapDescription.excluding_processes_for_device_stream(
            [21], "BuiltInSpeakerDevice", 1
        )
    )

    assert included.processes == [11, 12]
    assert included.device_uid == "BuiltInSpeakerDevice"
    assert included.stream == 2
    assert included.is_exclusive is False

    assert excluded.processes == [21]
    assert excluded.device_uid == "BuiltInSpeakerDevice"
    assert excluded.stream == 1
    assert excluded.is_exclusive is True


def test_device_stream_factory_preserves_stream_zero(monkeypatch: Any) -> None:
    _install_fake_tap_description(monkeypatch)

    stream = _make_audio_device_stream(
        device_uid="BuiltInSpeakerDevice", stream_index=0
    )

    included = tap_description_module.TapDescription.of_processes_for_device_stream(
        [11], stream
    )

    assert included.device_uid == "BuiltInSpeakerDevice"
    assert included.stream == 0


def test_device_stream_factory_rejects_input_stream(monkeypatch: Any) -> None:
    _install_fake_tap_description(monkeypatch)

    stream = _make_audio_device_stream(
        device_uid="BuiltInMicDevice",
        device_name="Built-in Microphone",
        stream_index=0,
        direction="input",
    )

    with pytest.raises(ValueError, match="require an output stream"):
        tap_description_module.TapDescription.of_processes_for_device_stream(
            [11], stream
        )


def test_uuid_setter_round_trips_on_real_description() -> None:
    tap_description = tap_description_module.TapDescription()
    new_uuid = "1F0E42F6-93D5-4E29-BB65-9D4E5A9C2B01"

    tap_description.uuid = new_uuid

    assert tap_description.uuid == new_uuid


def test_uuid_setter_rejects_invalid_uuid_string() -> None:
    tap_description = tap_description_module.TapDescription()
    original_uuid = tap_description.uuid

    with pytest.raises(ValueError, match="Invalid UUID string"):
        tap_description.uuid = "not-a-uuid"

    assert tap_description.uuid == original_uuid


def test_bundle_id_taps_supported_reports_a_bool() -> None:
    assert isinstance(tap_description_module.bundle_id_taps_supported(), bool)


def test_bundle_ids_round_trip_when_supported() -> None:
    tap_description = tap_description_module.TapDescription()

    assert tap_description.bundle_ids == []

    if not tap_description_module.bundle_id_taps_supported():
        with pytest.raises(RuntimeError, match="macOS 26 or later"):
            tap_description.bundle_ids = ["com.apple.Music"]
        return

    tap_description.bundle_ids = ["com.apple.Music", "us.zoom.xos"]

    assert tap_description.bundle_ids == ["com.apple.Music", "us.zoom.xos"]


def test_bundle_ids_treats_bare_string_as_one_id() -> None:
    if not tap_description_module.bundle_id_taps_supported():
        pytest.skip("bundle-ID taps require macOS 26 or later")
    tap_description = tap_description_module.TapDescription()

    tap_description.bundle_ids = "com.apple.Music"

    assert tap_description.bundle_ids == ["com.apple.Music"]


def test_bundle_ids_empty_string_still_clears_the_list() -> None:
    if not tap_description_module.bundle_id_taps_supported():
        pytest.skip("bundle-ID taps require macOS 26 or later")
    tap_description = tap_description_module.TapDescription()
    tap_description.bundle_ids = "com.apple.Music"

    tap_description.bundle_ids = ""

    assert tap_description.bundle_ids == []


def test_process_restore_enabled_round_trips_when_supported() -> None:
    tap_description = tap_description_module.TapDescription()

    if not tap_description_module.bundle_id_taps_supported():
        assert tap_description.process_restore_enabled is False
        with pytest.raises(RuntimeError, match="macOS 26 or later"):
            tap_description.process_restore_enabled = True
        return

    tap_description.process_restore_enabled = True
    assert tap_description.process_restore_enabled is True

    tap_description.process_restore_enabled = False
    assert tap_description.process_restore_enabled is False
