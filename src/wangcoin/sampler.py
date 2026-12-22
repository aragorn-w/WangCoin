#!/usr/bin/python3 -I
"""Takes one NVML sample of every GPU and prints it as one line of JSON.

A program of its own because reading NVML opens the GPUs: from before that until
this process ends it holds the sampler lock, which driver upgrades take too.
Usage: sampler.py [STATE_FOLDER]. Exit status: 0 sampled, 3 not sampled.
"""

import ctypes
import fcntl
import json
import os
import sys
from ctypes import byref, c_int, c_uint, c_ulonglong
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wangcoin.cards import Paths, counts, dpkg_busy, holds  # noqa: E402

KEYS = ("pids", "util", "temp", "power", "limit", "throttle")
MAX_PROCESSES = 1024  # of one kind on one GPU; with more the sample fails
# Hardware slowdown, heat (two kinds) and power brake. Not the power limit: a busy
# card is always at it, and idle ones report it too.
THROTTLE = 0x8 | 0x20 | 0x40 | 0x80


# The structures and calls below are those of nvml.h, API version 13.
class ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("pid", c_uint),
        ("usedGpuMemory", c_ulonglong),
        ("gpuInstanceId", c_uint),
        ("computeInstanceId", c_uint),
    ]


class Utilization(ctypes.Structure):
    _fields_ = [("gpu", c_uint), ("memory", c_uint)]


class Temperature(ctypes.Structure):
    _fields_ = [("version", c_uint), ("sensorType", c_int), ("temperature", c_int)]


class Nvml:
    """libnvidia-ml, loaded by init(). A call that fails raises."""

    def init(self) -> None:
        self.lib = ctypes.CDLL("libnvidia-ml.so.1")
        self.lib.nvmlErrorString.restype = ctypes.c_char_p
        self._call("nvmlInit_v2")

    def shutdown(self) -> None:
        self.lib.nvmlShutdown()

    def gpus(self) -> dict:
        count = c_uint()
        self._call("nvmlDeviceGetCount_v2", byref(count))
        return dict(self._gpu(index) for index in range(count.value))

    def _call(self, name: str, *args) -> None:
        code = getattr(self.lib, name)(*args)
        if code:
            text = self.lib.nvmlErrorString(code).decode()
            raise RuntimeError(f"{name}: {text}")

    def _gpu(self, index: int) -> tuple[str, dict]:
        gpu = ctypes.c_void_p()
        self._call("nvmlDeviceGetHandleByIndex_v2", index, byref(gpu))
        uuid = ctypes.create_string_buffer(96)
        self._call("nvmlDeviceGetUUID", gpu, uuid, len(uuid))
        pids = set()
        for kind in ("Compute", "Graphics", "MPSCompute"):
            count, found = c_uint(MAX_PROCESSES), (ProcessInfo * MAX_PROCESSES)()
            name = f"nvmlDeviceGet{kind}RunningProcesses_v3"
            self._call(name, gpu, byref(count), found)
            pids.update(info.pid for info in found[: count.value])
        util, reasons = Utilization(), c_ulonglong()
        power, limit = c_uint(), c_uint()  # in milliwatts
        temp = Temperature(version=ctypes.sizeof(Temperature) | 1 << 24)
        self._call("nvmlDeviceGetUtilizationRates", gpu, byref(util))
        self._call("nvmlDeviceGetTemperatureV", gpu, byref(temp))
        self._call("nvmlDeviceGetPowerUsage", gpu, byref(power))
        self._call("nvmlDeviceGetEnforcedPowerLimit", gpu, byref(limit))
        self._call("nvmlDeviceGetCurrentClocksEventReasons", gpu, byref(reasons))
        return uuid.value.decode(), {
            "pids": sorted(pids),
            "util": util.gpu,
            "temp": temp.temperature,
            "power": round(power.value / 1000, 1),
            "limit": round(limit.value / 1000, 1),
            "throttle": reasons.value & THROTTLE,
        }


def _refused(why: str) -> dict:
    return {"ok": False, "why": why}


def sample(p: Paths, nvml) -> dict:
    """One sample, or why there is none. Call it once per process: it keeps the lock."""
    try:
        # Opened first and never closed, so that the kernel lets it go when the
        # process ends, however it ends, and after the GPUs NVML opened.
        lock = os.open(p.state / "sampler", os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _refused("maintenance")
        if not os.path.samestat(os.fstat(lock), os.stat(p.state / "sampler")):
            return _refused("maintenance")  # removed or replaced before the lock
        if any(counts(p, hold) for hold in holds(p, "maintenance")):
            return _refused("maintenance")
        if dpkg_busy(p):
            return _refused("dpkg")
        nvml.init()
        try:
            gpus = nvml.gpus()
        finally:
            nvml.shutdown()
    except Exception as error:
        return _refused(f"nvml: {error}")
    return {
        "ok": True,
        "gpus": {uuid: {key: gpu[key] for key in KEYS} for uuid, gpu in gpus.items()},
    }


def main() -> int:
    p = Paths(state=Path(sys.argv[1])) if sys.argv[1:] else Paths()
    out = sample(p, Nvml())
    print(json.dumps(out))
    return 0 if out["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
