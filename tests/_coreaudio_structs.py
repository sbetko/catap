"""ctypes declarations of the Core Audio structures an IOProc receives.

catap's Python code never builds these; tests use them to call the native
IOProc the way Core Audio does.
"""

from __future__ import annotations

import ctypes

kAudioTimeStampSampleTimeValid = 1 << 0


class AudioBuffer(ctypes.Structure):
    """One element of an AudioBufferList's ``mBuffers`` array."""

    _fields_ = [
        ("mNumberChannels", ctypes.c_uint32),
        ("mDataByteSize", ctypes.c_uint32),
        ("mData", ctypes.c_void_p),
    ]


class AudioTimeStamp(ctypes.Structure):
    _fields_ = [
        ("mSampleTime", ctypes.c_double),
        ("mHostTime", ctypes.c_uint64),
        ("mRateScalar", ctypes.c_double),
        ("mWordClockTime", ctypes.c_uint64),
        ("mSMPTETime", ctypes.c_uint8 * 24),
        ("mFlags", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]
