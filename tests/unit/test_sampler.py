import ctypes
import fcntl
import json
import subprocess
from types import SimpleNamespace

import pytest
from conftest import EARLIER_BOOT, uuid

from wangcoin import sampler

GPU = {"pids": [71, 72], "util": 99, "temp": 61, "power": 348.5, "limit": 390.0}
GPU |= {"throttle": 0x20}


class FakeNvml:
    """Records its calls and runs `during` in each of them."""

    def __init__(self, gpus=None, during=lambda: None):
        self.calls = []
        self.answer = gpus or {}
        self.during = during

    def _called(self, name):
        self.calls.append(name)
        self.during()

    def init(self):
        self._called("init")

    def gpus(self):
        self._called("gpus")
        return self.answer

    def shutdown(self):
        self._called("shutdown")


def maintenance_could_start(host) -> bool:
    """Whether the lock can be had shared, which one held shared would allow."""
    with (host.paths.state / "sampler").open() as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def raises(error):
    def fail(*_):
        raise error

    return fail


def refusal(out):
    assert out.keys() == {"ok", "why"} and out["ok"] is False
    return out["why"]


@pytest.mark.parametrize("shared", [True, False])  # maintenance; another sampler
def test_refuses_without_the_lock(host, shared):
    fake = FakeNvml()
    with host.locked(host.paths.state / "sampler", shared=shared):
        assert refusal(sampler.sample(host.paths, fake)) == "maintenance"
    assert fake.calls == []


@pytest.mark.parametrize("replaced", [True, False])
def test_refuses_with_the_lock_of_a_removed_file(host, monkeypatch, replaced):
    path = host.paths.state / "sampler"

    def flock(fd, how):  # wangcoin is removed, or installed again, just before
        path.unlink()
        if replaced:
            path.touch()

    monkeypatch.setattr(sampler.fcntl, "flock", flock)
    fake = FakeNvml()
    assert sampler.sample(host.paths, fake)["ok"] is False
    assert fake.calls == []


def test_refuses_while_a_maintenance_registration_counts(host):
    fake = FakeNvml()
    host.cgroup("/system.slice/upgrade.scope", True)
    host.hold("maintenance", target="/system.slice/upgrade.scope")
    assert refusal(sampler.sample(host.paths, fake)) == "maintenance"
    assert fake.calls == []


def test_refuses_if_the_registrations_cannot_be_read(host):
    fake = FakeNvml()
    (host.paths.state / "holds/maintenance").rmdir()
    assert refusal(sampler.sample(host.paths, fake)) == "maintenance"
    assert fake.calls == []


def test_refuses_during_a_package_transaction(host):
    fake = FakeNvml()
    p = host.changed(
        locks=host.root / "none"
    )  # cards.dpkg_busy's own tests do the rest
    assert refusal(sampler.sample(p, fake)) == "dpkg"
    assert fake.calls == []


def test_registrations_that_do_not_stop_a_sample(host):
    host.hold("maintenance")  # its cgroup is gone
    host.hold("maintenance", "sticky", "upgrade", boot=EARLIER_BOOT)
    host.hold(0, "sticky", "wolf")  # a card, not maintenance
    assert sampler.sample(host.paths, FakeNvml())["ok"] is True


def test_checks_come_after_the_lock(host, monkeypatch):
    seen = []
    for name in ("holds", "dpkg_busy"):
        real = getattr(sampler, name)

        def checked(*args, real=real):
            seen.append(maintenance_could_start(host))
            return real(*args)

        monkeypatch.setattr(sampler, name, checked)
    out = sampler.sample(host.paths, FakeNvml())
    assert out == {"ok": True, "gpus": {}}
    assert seen == [False, False]


def test_holds_the_lock_while_nvml_is_open_and_after(host):
    (host.paths.state / "sampler").chmod(0o444)  # belongs to root on a real host
    assert maintenance_could_start(host)
    seen = []
    fake = FakeNvml(during=lambda: seen.append(maintenance_could_start(host)))
    assert sampler.sample(host.paths, fake)["ok"] is True
    assert fake.calls == ["init", "gpus", "shutdown"]
    assert seen == [False, False, False]
    assert not maintenance_could_start(host)  # not before the process ends


def test_pids_only(host):
    private = {"name": "python secret.py", "cmdline": "secret", "memory": 7}
    fake = FakeNvml({uuid("a"): GPU | private, uuid("b"): GPU | {"pids": []}})
    out = sampler.sample(host.paths, fake)
    assert out == {
        "ok": True,
        "gpus": {uuid("a"): GPU, uuid("b"): GPU | {"pids": []}},
    }


def test_missing_lock_file_is_a_failed_sample(host):
    fake = FakeNvml()
    (host.paths.state / "sampler").unlink()
    why = refusal(sampler.sample(host.paths, fake))
    assert "No such file" in why and fake.calls == []


def run_main(host, monkeypatch, capsys, fake):
    monkeypatch.setattr(sampler, "Nvml", lambda: fake)
    monkeypatch.setattr(sampler, "Paths", lambda: host.paths)
    monkeypatch.setattr(sampler.sys, "argv", ["sampler.py"])
    status = sampler.main()
    [line] = capsys.readouterr().out.splitlines()
    return status, json.loads(line)


def test_program_prints_one_line(host, monkeypatch, capsys):
    fake = FakeNvml({uuid("a"): GPU})
    status, out = run_main(host, monkeypatch, capsys, fake)
    assert (status, out) == (0, {"ok": True, "gpus": {uuid("a"): GPU}})


@pytest.mark.parametrize("step", ["init", "gpus"])
def test_nvml_error(host, monkeypatch, capsys, step):
    fake = FakeNvml()
    setattr(fake, step, raises(RuntimeError("Driver Not Loaded")))
    status, out = run_main(host, monkeypatch, capsys, fake)
    assert (status, refusal(out)) == (3, "nvml: Driver Not Loaded")
    assert fake.calls == (["init", "shutdown"] if step == "gpus" else [])


def test_program_refuses_on_its_own(host):
    # The real program and the real NVML class, which must not be reached.
    with host.locked(host.paths.state / "sampler", shared=True):
        done = subprocess.run(
            [sampler.__file__, host.paths.state], capture_output=True, text=True
        )
    assert (done.returncode, done.stderr) == (3, "")
    assert json.loads(done.stdout) == {"ok": False, "why": "maintenance"}


# The real NVML class on a stand-in for libnvidia-ml

FIRST_HANDLE = 0x7F00_0000_1000  # a pointer: it needs all 64 bits
LISTS = [
    f"nvmlDeviceGet{kind}RunningProcesses_v3"
    for kind in ("Compute", "Graphics", "MPSCompute")
]
READS = [
    *LISTS,
    "nvmlDeviceGetCount_v2",
    "nvmlDeviceGetHandleByIndex_v2",
    "nvmlDeviceGetUUID",
    "nvmlDeviceGetUtilizationRates",
    "nvmlDeviceGetTemperatureV",
    "nvmlDeviceGetPowerUsage",
    "nvmlDeviceGetEnforcedPowerLimit",
    "nvmlDeviceGetCurrentClocksEventReasons",
]


def target(reference, size):
    """What a call may write through this reference: `size` bytes in nvml.h."""
    assert ctypes.sizeof(reference._obj) == size
    return reference._obj


def fills(size, **fields):
    """A call that writes fields of its last argument: one value for each GPU."""

    def call(gpu, *args):
        out = target(args[-1], size)
        for name, values in fields.items():
            setattr(out, name, values[gpu.value - FIRST_HANDLE])
        return 0

    return call


def processes(*of_gpus):
    """A process list for each GPU; refuses an array that is too small, as NVML does."""

    def call(gpu, count, infos):
        pids = of_gpus[gpu.value - FIRST_HANDLE]
        count = target(count, 4)
        room, count.value = count.value, len(pids)
        assert ctypes.sizeof(infos) == room * 24  # NVML would write that far
        if len(pids) > room:
            return 7  # NVML_ERROR_INSUFFICIENT_SIZE
        for info, pid in zip(infos, pids, strict=False):
            info.pid, info.usedGpuMemory = pid, 0xFFFF_FFFF_FFFF_FFFF
        return 0

    return call


@pytest.fixture
def lib(monkeypatch):
    """Two GPUs, one busy and one idle, no processes. Tests replace single calls."""
    temperatures = fills(12, temperature=(61, 40))

    def count(out):
        target(out, 4).value = 2
        return 0

    def handle(index, out):
        target(out, 8).value = FIRST_HANDLE + index
        return 0

    def name(gpu, out, size):
        assert ctypes.sizeof(out) == size >= 96  # NVML_DEVICE_UUID_V2_BUFFER_SIZE
        out.value = uuid("ab"[gpu.value - FIRST_HANDLE]).encode()
        return 0

    def temperature(gpu, out):
        assert (out._obj.version, out._obj.sensorType) == (0x100000C, 0)
        return temperatures(gpu, out)

    def error_string(code):
        # Without this ctypes cuts the returned pointer down to an int
        assert lib.nvmlErrorString.restype is ctypes.c_char_p
        return f"error {code}".encode()

    lib = SimpleNamespace(
        calls=[],
        nvmlInit_v2=lambda: lib.calls.append("init") or 0,
        nvmlShutdown=lambda: lib.calls.append("shutdown") or 0,
        nvmlErrorString=error_string,
        nvmlDeviceGetCount_v2=count,
        nvmlDeviceGetHandleByIndex_v2=handle,
        nvmlDeviceGetUUID=name,
        nvmlDeviceGetUtilizationRates=fills(8, gpu=(99, 0), memory=(50, 1)),
        nvmlDeviceGetTemperatureV=temperature,
        nvmlDeviceGetPowerUsage=fills(4, value=(348_512, 21_040)),
        nvmlDeviceGetEnforcedPowerLimit=fills(4, value=(390_000, 350_000)),
        nvmlDeviceGetCurrentClocksEventReasons=fills(8, value=(0x24, 0x1)),
        **{name: processes((), ()) for name in LISTS},
    )

    def load(name):
        lib.calls.append(name)
        return lib

    monkeypatch.setattr(sampler.ctypes, "CDLL", load)
    return lib


def test_layout_as_in_nvml_h():
    # What a C compiler says about nvml.h, API version 13: (offset, size)
    def layout(struct):
        fields = [(name, getattr(struct, name)) for name, _ in struct._fields_]
        return ctypes.sizeof(struct), {n: (f.offset, f.size) for n, f in fields}

    assert layout(sampler.ProcessInfo) == (
        24,
        {
            "pid": (0, 4),
            "usedGpuMemory": (8, 8),
            "gpuInstanceId": (16, 4),
            "computeInstanceId": (20, 4),
        },
    )
    assert layout(sampler.Utilization) == (8, {"gpu": (0, 4), "memory": (4, 4)})
    assert layout(sampler.Temperature) == (
        12,
        {"version": (0, 4), "sensorType": (4, 4), "temperature": (8, 4)},
    )


def test_real_class_reads_every_gpu(host, lib):
    lib.nvmlDeviceGetComputeRunningProcesses_v3 = processes((72, 71), ())
    lib.nvmlDeviceGetGraphicsRunningProcesses_v3 = processes((72, 5), (6,))
    lib.nvmlDeviceGetMPSComputeRunningProcesses_v3 = processes((), (90,))
    nvml = sampler.Nvml()
    assert lib.calls == []  # nothing is loaded before init()
    busy = GPU | {"pids": [5, 71, 72]}
    idle = {"pids": [6, 90], "util": 0, "temp": 40, "power": 21.0, "limit": 350.0}
    idle |= {"throttle": 0}
    assert sampler.sample(host.paths, nvml) == {
        "ok": True,
        "gpus": {uuid("a"): busy, uuid("b"): idle},
    }
    assert lib.calls == ["libnvidia-ml.so.1", "init", "shutdown"]


@pytest.mark.parametrize(
    ("reasons", "throttle"),
    # idle; the power limit, also seen on idle cards; the other harmless ones
    [(0x1, 0), (0x4, 0), (0x112, 0)]
    # hardware slowdown, heat (seen by software, by hardware), power brake
    + [(bit, bit) for bit in (0x8, 0x20, 0x40, 0x80)],
)
def test_throttle_means_heat_or_hardware_protection(host, lib, reasons, throttle):
    lib.nvmlDeviceGetCurrentClocksEventReasons = fills(8, value=(reasons, reasons))
    gpus = sampler.sample(host.paths, sampler.Nvml())["gpus"]
    assert [gpu["throttle"] for gpu in gpus.values()] == [throttle, throttle]


@pytest.mark.parametrize("name", READS)
def test_a_read_that_fails_fails_the_sample(host, lib, name):
    setattr(lib, name, lambda *_: 3)
    why = refusal(sampler.sample(host.paths, sampler.Nvml()))
    assert why == f"nvml: {name}: error 3"
    assert lib.calls[-1] == "shutdown"


@pytest.mark.parametrize("name", LISTS)
def test_more_processes_than_there_is_room_for_fail_the_sample(host, lib, name):
    setattr(lib, name, processes((), range(100_000)))
    why = refusal(sampler.sample(host.paths, sampler.Nvml()))
    assert why == f"nvml: {name}: error 7"


def test_driver_not_loaded(host, lib):
    lib.nvmlInit_v2 = lambda: 9
    why = refusal(sampler.sample(host.paths, sampler.Nvml()))
    assert why == "nvml: nvmlInit_v2: error 9"


def test_library_without_one_of_the_calls(host, lib):
    del lib.nvmlDeviceGetTemperatureV
    why = refusal(sampler.sample(host.paths, sampler.Nvml()))
    assert why.startswith("nvml: ") and "nvmlDeviceGetTemperatureV" in why


def test_no_library(host, monkeypatch):
    monkeypatch.setattr(sampler.ctypes, "CDLL", raises(OSError("no such library")))
    why = refusal(sampler.sample(host.paths, sampler.Nvml()))
    assert why == "nvml: no such library"
