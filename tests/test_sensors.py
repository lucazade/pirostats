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
                        lambda *a, **k: "52.05, 30, 12, [N/A], 7\n")
    assert sensors._read_nvidia_smi() == (52, 30, 12, 7, None)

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
