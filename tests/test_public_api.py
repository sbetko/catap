"""Tests for package-level API behavior."""

from __future__ import annotations

import importlib
import sys

import pytest


def _purge_catap_modules() -> None:
    for module_name in list(sys.modules):
        if module_name == "catap" or module_name.startswith("catap."):
            sys.modules.pop(module_name, None)


def test_all_lists_exactly_the_public_names() -> None:
    module = importlib.import_module("catap")

    assert module.__all__ == [
        "AmbiguousAudioDeviceError",
        "AmbiguousAudioProcessError",
        "AudioBuffer",
        "AudioDevice",
        "AudioDeviceNotFoundError",
        "AudioDeviceStream",
        "AudioProcess",
        "AudioProcessNotFoundError",
        "AudioRecorder",
        "AudioStreamFormat",
        "AudioTap",
        "AudioTapNotFoundError",
        "DriftCompensationQuality",
        "MultitrackAudioRecorder",
        "MultitrackRecordingSession",
        "RecordingSession",
        "TapDescription",
        "TapMuteBehavior",
        "TapStreamFormat",
        "UnsupportedTapFormatError",
        "bundle_id_taps_supported",
        "create_process_tap",
        "destroy_process_tap",
        "events",
        "find_audio_device_by_name",
        "find_audio_device_by_uid",
        "find_process_by_name",
        "find_process_by_pid",
        "find_tap_by_uid",
        "get_tap_description",
        "get_tap_format",
        "list_audio_devices",
        "list_audio_processes",
        "list_audio_taps",
        "record_bundle_ids",
        "record_device",
        "record_multitrack",
        "record_process",
        "record_processes",
        "record_system_audio",
        "record_tap",
        "set_tap_description",
    ]
    assert isinstance(module.__version__, str)


def test_type_checkers_accept_catap_events() -> None:
    import catap

    # This already works at runtime because other catap modules import
    # catap.events, but ty rejects the attribute access unless
    # catap/__init__.py imports the submodule explicitly.
    assert catap.events is importlib.import_module("catap.events")


def test_public_exports_reference_expected_symbols() -> None:
    module = importlib.import_module("catap")
    device_module = importlib.import_module("catap.bindings.device")
    recorder_module = importlib.import_module("catap.recorder")
    audio_buffer_module = importlib.import_module("catap.audio_buffer")
    drift_module = importlib.import_module("catap.drift")
    tap_module = importlib.import_module("catap.bindings.tap_description")
    visible_tap_module = importlib.import_module("catap.bindings.tap")
    process_module = importlib.import_module("catap.bindings.process")
    hardware_module = importlib.import_module("catap.bindings.hardware")
    session_module = importlib.import_module("catap.session")

    assert module.AmbiguousAudioDeviceError is device_module.AmbiguousAudioDeviceError
    assert module.AudioDevice is device_module.AudioDevice
    assert module.AudioDeviceStream is device_module.AudioDeviceStream
    assert module.AudioBuffer is audio_buffer_module.AudioBuffer
    assert module.AudioStreamFormat is audio_buffer_module.AudioStreamFormat
    assert module.AudioRecorder is recorder_module.AudioRecorder
    assert module.DriftCompensationQuality is drift_module.DriftCompensationQuality
    assert module.UnsupportedTapFormatError is recorder_module.UnsupportedTapFormatError
    assert module.UnsupportedTapFormatError.__module__ == "catap.recorder"
    assert module.TapDescription is tap_module.TapDescription
    assert module.TapMuteBehavior is tap_module.TapMuteBehavior
    assert (
        module.AmbiguousAudioProcessError is process_module.AmbiguousAudioProcessError
    )
    assert module.AudioProcess is process_module.AudioProcess
    assert module.AudioTap is visible_tap_module.AudioTap
    assert module.AudioTapNotFoundError is visible_tap_module.AudioTapNotFoundError
    assert module.list_audio_devices is device_module.list_audio_devices
    assert module.find_audio_device_by_name is device_module.find_audio_device_by_name
    assert module.find_audio_device_by_uid is device_module.find_audio_device_by_uid
    assert module.list_audio_processes is process_module.list_audio_processes
    assert module.find_process_by_name is process_module.find_process_by_name
    assert module.list_audio_taps is visible_tap_module.list_audio_taps
    assert module.find_tap_by_uid is visible_tap_module.find_tap_by_uid
    assert module.create_process_tap is hardware_module.create_process_tap
    assert module.destroy_process_tap is hardware_module.destroy_process_tap
    assert module.AudioProcessNotFoundError is session_module.AudioProcessNotFoundError
    assert module.RecordingSession is session_module.RecordingSession
    assert module.record_tap is session_module.record_tap
    assert module.record_process is session_module.record_process
    assert module.record_system_audio is session_module.record_system_audio


def test_unknown_attribute_raises_attribute_error() -> None:
    module = importlib.import_module("catap")

    with pytest.raises(AttributeError):
        module.__getattribute__("this_attribute_does_not_exist")


def test_import_raises_on_non_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    _purge_catap_modules()

    try:
        with pytest.raises(
            ImportError, match=r"catap only supports macOS 14\.2 or later\."
        ):
            importlib.import_module("catap")
    finally:
        _purge_catap_modules()


def test_import_raises_on_old_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "platform.mac_ver",
        lambda: ("13.6.7", ("", "", ""), ""),
    )
    _purge_catap_modules()

    try:
        with pytest.raises(
            ImportError,
            match=r"catap requires macOS 14\.2 or later\. Detected macOS 13\.6\.7\.",
        ):
            importlib.import_module("catap")
    finally:
        _purge_catap_modules()
