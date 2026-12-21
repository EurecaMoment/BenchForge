"""Denoise RGB on the CPU while keeping native geometry buffers untouched."""

import ctypes
from ctypes.util import find_library
from functools import lru_cache
from pathlib import Path
from threading import Lock
import sys

import numpy as np


OIDN_DEVICE_TYPE_CPU = 1
OIDN_FORMAT_FLOAT3 = 3


class CPUImageDenoiser:
    def __init__(self, library):
        self.library = ctypes.CDLL(str(library))
        self.lock = Lock()
        handle = ctypes.c_void_p
        string = ctypes.c_char_p
        size = ctypes.c_size_t
        signatures = {
            'oidnNewDevice': ([ctypes.c_int], handle),
            'oidnSetDeviceInt': ([handle, string, ctypes.c_int], None),
            'oidnCommitDevice': ([handle], None),
            'oidnGetDeviceError': ([handle, ctypes.POINTER(string)], ctypes.c_int),
            'oidnNewFilter': ([handle, string], handle),
            'oidnSetSharedFilterImage': ([handle, string, handle, ctypes.c_int, size, size, size, size, size], None),
            'oidnSetFilterBool': ([handle, string, ctypes.c_bool], None),
            'oidnCommitFilter': ([handle], None),
            'oidnExecuteFilter': ([handle], None),
            'oidnReleaseFilter': ([handle], None),
            'oidnReleaseDevice': ([handle], None),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.library, name)
            function.argtypes = args
            function.restype = result
        self.device = self.library.oidnNewDevice(OIDN_DEVICE_TYPE_CPU)
        try:
            self.check_error()
            if not self.device:
                raise RuntimeError('Open Image Denoise did not create a CPU device')
            self.library.oidnSetDeviceInt(self.device, b'numThreads', 8)
            self.library.oidnCommitDevice(self.device)
            self.check_error()
        except Exception:
            if self.device:
                self.library.oidnReleaseDevice(self.device)
            raise

    def check_error(self):
        message = ctypes.c_char_p()
        if self.library.oidnGetDeviceError(self.device, ctypes.byref(message)):
            detail = (message.value or b'unknown error').decode(errors='replace')
            raise RuntimeError(f'Open Image Denoise CPU: {detail}')

    def __call__(self, rgb):
        if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[-1] != 3:
            raise ValueError('Open Image Denoise requires a uint8 RGB image')
        color = np.ascontiguousarray(rgb, dtype=np.float32)
        color /= 255
        output = np.empty_like(color)
        height, width = color.shape[:2]
        with self.lock:
            filter_handle = self.library.oidnNewFilter(self.device, b'RT')
            if not filter_handle:
                self.check_error()
                raise RuntimeError('Open Image Denoise did not create an RT filter')
            try:
                self.library.oidnSetFilterBool(filter_handle, b'srgb', True)
                for name, pixels in ((b'color', color), (b'output', output)):
                    self.library.oidnSetSharedFilterImage(
                        filter_handle, name, pixels.ctypes.data, OIDN_FORMAT_FLOAT3, width, height, 0, 0, 0)
                self.library.oidnCommitFilter(filter_handle)
                self.check_error()
                self.library.oidnExecuteFilter(filter_handle)
                self.check_error()
            finally:
                self.library.oidnReleaseFilter(filter_handle)
        if not np.isfinite(output).all():
            raise RuntimeError('Open Image Denoise returned non-finite RGB values')
        return np.rint(output.clip(0, 1) * 255).astype(np.uint8)


_startup = Lock()


@lru_cache(maxsize=1)
def _cpu_denoiser():
    package = Path(sys.prefix) / 'oidn' / 'lib' / 'libOpenImageDenoise.so.2'
    library = package if package.is_file() else find_library('OpenImageDenoise')
    if not library:
        raise RuntimeError('Install Open Image Denoise 2 in the BenchForge backend environment')
    return CPUImageDenoiser(library)


def cpu_denoiser():
    with _startup:
        return _cpu_denoiser()
