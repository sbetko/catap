"""AudioToolbox bindings for PCM conversion."""

from __future__ import annotations

import ctypes

_AudioToolbox = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox"
)


class AudioStreamBasicDescription(ctypes.Structure):
    """Core Audio stream format description."""

    _fields_ = [
        ("mSampleRate", ctypes.c_double),
        ("mFormatID", ctypes.c_uint32),
        ("mFormatFlags", ctypes.c_uint32),
        ("mBytesPerPacket", ctypes.c_uint32),
        ("mFramesPerPacket", ctypes.c_uint32),
        ("mBytesPerFrame", ctypes.c_uint32),
        ("mChannelsPerFrame", ctypes.c_uint32),
        ("mBitsPerChannel", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


kAudioFormatLinearPCM = int.from_bytes(b"lpcm", "big")
kAudioFormatFlagIsFloat = 1 << 0
kAudioFormatFlagIsBigEndian = 1 << 1
kAudioFormatFlagIsSignedInteger = 1 << 2
kAudioFormatFlagIsPacked = 1 << 3
kAudioFormatFlagIsNonInterleaved = 1 << 5

_AudioConverterNew = _AudioToolbox.AudioConverterNew
_AudioConverterNew.argtypes = [
    ctypes.POINTER(AudioStreamBasicDescription),
    ctypes.POINTER(AudioStreamBasicDescription),
    ctypes.POINTER(ctypes.c_void_p),
]
_AudioConverterNew.restype = ctypes.c_int32

_AudioConverterConvertBuffer = _AudioToolbox.AudioConverterConvertBuffer
_AudioConverterConvertBuffer.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
    ctypes.c_void_p,
]
_AudioConverterConvertBuffer.restype = ctypes.c_int32

_AudioConverterDispose = _AudioToolbox.AudioConverterDispose
_AudioConverterDispose.argtypes = [ctypes.c_void_p]
_AudioConverterDispose.restype = ctypes.c_int32


def _check_status(status: int, action: str) -> None:
    """Raise OSError when an AudioToolbox call fails."""
    if status != 0:
        raise OSError(f"{action}: status {status}")


def make_linear_pcm_asbd(
    sample_rate: float,
    num_channels: int,
    bits_per_sample: int,
    *,
    is_float: bool,
) -> AudioStreamBasicDescription:
    """Create an interleaved linear PCM AudioStreamBasicDescription."""
    bytes_per_sample = bits_per_sample // 8
    flags = kAudioFormatFlagIsPacked | (
        kAudioFormatFlagIsFloat if is_float else kAudioFormatFlagIsSignedInteger
    )
    bytes_per_frame = num_channels * bytes_per_sample
    return AudioStreamBasicDescription(
        sample_rate,
        kAudioFormatLinearPCM,
        flags,
        bytes_per_frame,
        1,
        bytes_per_frame,
        num_channels,
        bits_per_sample,
        0,
    )


class PcmAudioConverter:
    """Reusable AudioConverter for fixed-ratio PCM conversions."""

    def __init__(
        self,
        source_format: AudioStreamBasicDescription,
        destination_format: AudioStreamBasicDescription,
    ) -> None:
        self._source_format = source_format
        self._destination_format = destination_format
        self._converter = ctypes.c_void_p()
        _check_status(
            _AudioConverterNew(
                ctypes.byref(self._source_format),
                ctypes.byref(self._destination_format),
                ctypes.byref(self._converter),
            ),
            "Failed to create AudioConverter",
        )
        self._source_bytes_per_frame = max(1, source_format.mBytesPerFrame)
        self._destination_bytes_per_frame = max(1, destination_format.mBytesPerFrame)
        self._output_buffer: ctypes.Array[ctypes.c_ubyte] | None = None

    def convert(self, data: bytes) -> memoryview:
        """Return PCM for the WAV writer to consume before the next conversion."""
        if type(data) is not bytes:
            raise TypeError("Expected an immutable PCM chunk")
        if not data:
            return memoryview(b"")

        byte_count = len(data)
        frames = byte_count // self._source_bytes_per_frame
        expected = frames * self._destination_bytes_per_frame
        if self._output_buffer is None or len(self._output_buffer) < expected:
            self._output_buffer = (ctypes.c_ubyte * expected)()

        # AudioConverter reads a const pointer with an explicit byte count.
        # ctypes can pass the entire immutable chunk directly, including zeros.
        size = ctypes.c_uint32(expected)
        _check_status(
            _AudioConverterConvertBuffer(
                self._converter,
                byte_count,
                data,
                size,
                self._output_buffer,
            ),
            "Failed to convert PCM buffer",
        )
        if size.value != expected:
            raise OSError(f"PCM conversion wrote {size.value} of {expected} bytes")
        return memoryview(self._output_buffer)[:expected]

    def close(self) -> None:
        """Dispose the underlying converter."""
        if self._converter is not None:
            status = _AudioConverterDispose(self._converter)
            self._converter = None
            _check_status(status, "Failed to dispose AudioConverter")

    def __enter__(self) -> PcmAudioConverter:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()
