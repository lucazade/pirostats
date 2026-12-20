import sensors
from config import Config


class _Part:
    """Minimal stand-in for psutil's sdiskpart (only .mountpoint is read)."""
    def __init__(self, mountpoint):
        self.mountpoint = mountpoint


# ── _resolve_mounts ───────────────────────────────────────────────────────────

def test_resolve_mounts_explicit_list_used_as_is():
    cfg = Config()
    cfg.disks.mounts = ["/", "/data"]
    assert sensors._resolve_mounts(cfg) == ["/", "/data"]


def test_resolve_mounts_auto_filters_to_roots_and_orders(monkeypatch):
    cfg = Config()  # mounts default "auto", auto_roots = /mnt /media /run/media
    parts = [
        _Part("/"), _Part("/boot"), _Part("/proc"),       # / kept, others dropped
        _Part("/run/media/user/Backup"),
        _Part("/mnt/data"),
        _Part("/media/x"),
    ]
    monkeypatch.setattr(sensors.psutil, "disk_partitions", lambda: parts)
    # "/" first, the rest sorted alphabetically
    assert sensors._resolve_mounts(cfg) == [
        "/", "/media/x", "/mnt/data", "/run/media/user/Backup"]


def test_resolve_mounts_auto_root_only_when_nothing_mounted(monkeypatch):
    cfg = Config()
    monkeypatch.setattr(sensors.psutil, "disk_partitions",
                        lambda: [_Part("/"), _Part("/boot/efi")])
    assert sensors._resolve_mounts(cfg) == ["/"]


def test_resolve_mounts_auto_ignores_bare_root_dir(monkeypatch):
    # "/mnt" itself (no trailing child) is not a watched mount; only children of
    # the roots count (startswith "/mnt/").
    cfg = Config()
    monkeypatch.setattr(sensors.psutil, "disk_partitions",
                        lambda: [_Part("/"), _Part("/mnt")])
    assert sensors._resolve_mounts(cfg) == ["/"]


# ── _read_nvidia_smi ──────────────────────────────────────────────────────────

def test_read_nvidia_smi_accepts_fractional_values(monkeypatch):
    # Some drivers print temperature.gpu as "52.05"; integers and "[N/A]" must
    # keep working (None for the unreadable field only).
    monkeypatch.setattr(sensors.subprocess, "check_output",
                        lambda *a, **k: "52.05, 30, 7, [N/A], 775, 4096\n")
    # (temp, usage, vram %, dec, fan, used MiB, total MiB)
    assert sensors._read_nvidia_smi() == (52, 30, 19, None, 7, 775, 4096)


def test_read_nvidia_smi_vram_is_occupancy_not_memory_controller_load(monkeypatch):
    # utilization.memory (the controller's busy time) is no longer queried: the
    # percentage is used/total, so an idle card with a full VRAM reads ~100%.
    queried = []
    def fake(cmd, **k):
        queried.append(cmd[1])
        return "40, 0, 25, 0, 4000, 4096\n"
    monkeypatch.setattr(sensors.subprocess, "check_output", fake)
    temp, usage, vram, *_ = sensors._read_nvidia_smi()
    assert "utilization.memory" not in queried[0]
    assert (usage, vram) == (0, 98)


def test_read_nvidia_smi_without_memory_columns_degrades_to_none(monkeypatch):
    monkeypatch.setattr(sensors.subprocess, "check_output",
                        lambda *a, **k: "40, 10, 25, 0, [N/A], [N/A]\n")
    assert sensors._read_nvidia_smi() == (40, 10, None, 0, 25, None, None)


def test_vram_percent_caps_and_guards():
    assert sensors._vram_percent(775, 4096) == 19
    assert sensors._vram_percent(4096, 4096) == 99        # two digits, like every percentage
    assert sensors._vram_percent(None, 4096) is None
    assert sensors._vram_percent(10, 0) is None


def test_read_amd_vram_converts_bytes_to_mib(tmp_path):
    used, total = tmp_path / "used", tmp_path / "total"
    used.write_text(str(3 * 1024 ** 3))
    total.write_text(str(12 * 1024 ** 3))
    hw = type("HW", (), {"amd_gpu_vram_used_path": used, "amd_gpu_vram_total_path": total})()
    assert sensors._read_amd_vram(hw) == (25, 3072, 12288)
    hw.amd_gpu_vram_total_path = tmp_path / "missing"
    assert sensors._read_amd_vram(hw) == (None, None, None)

# ── gpu_*_usage trace histories ───────────────────────────────────────────────

def _trace_cfg(interval=1.5):
    cfg = Config()
    cfg.display.history_interval = interval
    cfg.spark_panel.gpu_spark_length = cfg.spark_tooltip.gpu_spark_length = 4
    cfg.braille_panel.gpu_braille_length = cfg.braille_tooltip.gpu_braille_length = 3  # 6 samples
    return cfg


def test_gpu_trace_history_is_not_kept_without_a_trace_form():
    state, r = sensors.DaemonState(), sensors.Readings(gpu_usage=40, gpu_intel_usage=10)
    sensors._sample_gpu_trace_histories(state, _trace_cfg(), set(), r)
    assert state.gpu_nvidia_history == state.gpu_intel_history == state.gpu_amd_history == []
    assert r.gpu_nvidia_history == r.gpu_intel_history == r.gpu_amd_history == []


def test_gpu_trace_history_samples_only_the_wanted_gpu(monkeypatch):
    clock = iter([100.0, 102.0, 104.0])
    monkeypatch.setattr(sensors.time, "monotonic", lambda: next(clock))
    cfg, state = _trace_cfg(), sensors.DaemonState()
    caps = {"history:gpu_intel_usage"}
    for v in (10, 20, 30):
        r = sensors.Readings(gpu_usage=99, gpu_intel_usage=v)
        sensors._sample_gpu_trace_histories(state, cfg, caps, r)
    assert r.gpu_intel_history == [10, 20, 30]
    assert r.gpu_nvidia_history == [] and r.gpu_amd_history == []


def test_gpu_trace_history_is_throttled_and_capped(monkeypatch):
    clock = iter([100.0, 100.5, 102.0, 104.0, 106.0, 108.0, 110.0, 112.0, 114.0])
    monkeypatch.setattr(sensors.time, "monotonic", lambda: next(clock))
    cfg, state = _trace_cfg(), sensors.DaemonState()
    caps = {"history:gpu_nvidia_usage"}
    for v in range(9):
        r = sensors.Readings(gpu_usage=v)
        sensors._sample_gpu_trace_histories(state, cfg, caps, r)
    # 100.5 is inside the 1.5 s interval → sample 1 skipped; the buffer holds the
    # widest consumer (6 braille samples), newest last.
    assert r.gpu_nvidia_history == [3, 4, 5, 6, 7, 8]


def test_gpu_trace_history_is_dropped_when_the_form_goes_away(monkeypatch):
    monkeypatch.setattr(sensors.time, "monotonic", lambda: 100.0)
    cfg, state = _trace_cfg(), sensors.DaemonState()
    sensors._sample_gpu_trace_histories(
        state, cfg, {"history:gpu_amd_usage"}, sensors.Readings(gpu_amd_usage=5))
    assert state.gpu_amd_history == [5]
    sensors._sample_gpu_trace_histories(state, cfg, set(), sensors.Readings(gpu_amd_usage=5))
    assert state.gpu_amd_history == []


def test_gpu_trace_history_skips_a_poll_without_a_reading(monkeypatch):
    monkeypatch.setattr(sensors.time, "monotonic", lambda: 100.0)
    state = sensors.DaemonState(gpu_nvidia_history=[7])
    r = sensors.Readings(gpu_usage=None)
    sensors._sample_gpu_trace_histories(state, _trace_cfg(), {"history:gpu_nvidia_usage"}, r)
    assert r.gpu_nvidia_history == [7]


# ── _read_nvidia_pynvml ───────────────────────────────────────────────────────

class _FakeNvml:
    """The slice of pynvml the reader calls; `mem_fails` makes the memory query
    raise, as on a driver that doesn't expose it."""
    NVML_TEMPERATURE_GPU = 0

    nvmlMemory_v2 = 2

    def __init__(self, mem_fails=False, has_v2=True):
        self.mem_fails = mem_fails
        self.has_v2 = has_v2

    def nvmlDeviceGetTemperature(self, h, kind): return 47
    def nvmlDeviceGetUtilizationRates(self, h):
        return type("U", (), {"gpu": 3, "memory": 7})()   # memory = controller load, unused
    def nvmlDeviceGetFanSpeed(self, h): return 25
    def nvmlDeviceGetDecoderUtilization(self, h): return (0, 1000)

    def nvmlDeviceGetMemoryInfo(self, h, version=None):
        if self.mem_fails:
            raise RuntimeError("not supported")
        if version is not None and not self.has_v2:
            raise TypeError("takes 1 positional argument")
        mib = 1024 * 1024
        # v1 counts the driver's 67 MiB reserve as used; v2 (nvidia-smi's figure) doesn't
        used = 775 if version is not None else 775 + 67
        return type("M", (), {"used": used * mib, "total": 4096 * mib})()


def test_read_nvidia_pynvml_reports_vram_occupancy(monkeypatch):
    monkeypatch.setattr(sensors, "pynvml", _FakeNvml(), raising=False)
    monkeypatch.setattr(sensors, "_pynvml_handle_get", lambda: object())
    # (temp, usage, vram %, dec, fan, used MiB, total MiB): 19% = 775/4096, not the 7% load
    assert sensors._read_nvidia_pynvml() == (47, 3, 19, 0, 25, 775, 4096)


def test_read_nvidia_pynvml_falls_back_to_the_v1_memory_call(monkeypatch):
    monkeypatch.setattr(sensors, "pynvml", _FakeNvml(has_v2=False), raising=False)
    monkeypatch.setattr(sensors, "_pynvml_handle_get", lambda: object())
    assert sensors._read_nvidia_pynvml() == (47, 3, 21, 0, 25, 842, 4096)


def test_read_nvidia_pynvml_memory_failure_only_blanks_the_memory(monkeypatch):
    monkeypatch.setattr(sensors, "pynvml", _FakeNvml(mem_fails=True), raising=False)
    monkeypatch.setattr(sensors, "_pynvml_handle_get", lambda: object())
    assert sensors._read_nvidia_pynvml() == (47, 3, None, 0, 25, None, None)
