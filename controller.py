#!/usr/bin/python3 -I
"""Read supported hardware settings and apply one validated sysfs change."""
import json
import os
import grp
import pwd
from pathlib import Path
import re
import subprocess
import sys
import time

SYS = Path("/sys")
CPU = SYS / "devices/system/cpu/cpufreq"
ASPM = SYS / "module/pcie_aspm/parameters/policy"
VM = Path("/proc/sys/vm")
GPU_LEVELS = ["auto", "low", "high"]
FAN_LEVELS = ["auto", "70", "85", "100"]
FAN_TOLERANCE_PERCENT = 3
SERVICE = "io.github.DockHardwareTuning"
OBJECT = "/io/github/DockHardwareTuning"
LOGIN = "org.freedesktop.login1"
CPU_FAN_AUTO = Path("/run/dock-hardware-tuning/cpu-fan-auto")
GPU_FAN_AUTO_DIR = CPU_FAN_AUTO.parent


def read(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def write(path, value):
    with path.open("w", encoding="ascii") as stream:
        stream.write(value + "\n")


def number(path):
    try:
        return int(read(path))
    except ValueError:
        return None


def gpus():
    devices = {}
    for card in sorted((SYS / "class/drm").glob("card*")):
        if not re.fullmatch(r"card\d+", card.name):
            continue
        device = (card / "device").resolve()
        if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", device.name):
            continue
        if read(device / "vendor") != "0x1002" or (device / "driver").resolve().name != "amdgpu":
            continue
        hwmon = next((p for p in sorted((device / "hwmon").glob("hwmon*"))
                      if read(p / "name") == "amdgpu"), None)
        devices[device.name] = (device, hwmon)
    return devices


def fan_range(hwmon):
    low = number(hwmon / "pwm1_min")
    high = number(hwmon / "pwm1_max")
    if low is not None and high is not None and 0 <= low < high <= 255:
        return low, high
    return None


def gpu_fan_marker(pci):
    return GPU_FAN_AUTO_DIR / ("gpu-fan-" + pci + "-auto")


def fan_value(hwmon, pci=None):
    mode = read(hwmon / "pwm1_enable")
    if mode == "1" and pci and gpu_fan_marker(pci).exists():
        return "auto"
    if mode == "2":
        return "firmware-auto"
    duty = number(hwmon / "pwm1")
    limits = fan_range(hwmon)
    if mode == "1" and duty is not None and limits:
        return str(round(100 * duty / limits[1]))
    return "mode=" + mode if mode else ""


def disks():
    return {path.name: path for path in sorted((SYS / "block").glob("*"))
            if re.fullmatch(r"(?:sd[a-z]+|nvme[0-9]+n[0-9]+)", path.name)
            and "/virtual/" not in str(path.resolve())}


def disk_telemetry():
    mounted = {parts[4] for line in read(Path("/proc/self/mountinfo")).splitlines()
               for parts in [line.split()] if len(parts) >= 5}
    volumes = {}
    for mount in ("/", "/data"):
        if mount not in mounted:
            continue
        try:
            stats = os.statvfs(mount)
        except OSError:
            continue
        volumes[mount] = {"total": stats.f_blocks * stats.f_frsize,
                          "used": (stats.f_blocks - stats.f_bfree) * stats.f_frsize}
    result = []
    for name, device in disks().items():
        stats = read(device / "stat").split()
        sensors = sorted(device.glob("device/hwmon/hwmon*"))
        for parent in device.resolve().parents:
            if parent.name.startswith("nvme"):
                sensors.extend(sorted(parent.glob("hwmon/hwmon*")))
        temperature = next((value for sensor in sensors
                            for value in [number(sensor / "temp1_input")]
                            if value is not None), None)
        if len(stats) >= 7:
            result.append({"id": name, "read": int(stats[2]) * 512,
                           "write": int(stats[6]) * 512, "temperature": temperature})
    return {"disks": result, "volumes": volumes, "time": time.monotonic()}


def controls():
    result = {}
    policies = sorted(CPU.glob("policy*"))
    if policies:
        paths = [p / "scaling_governor" for p in policies]
        modes = set(read(policies[0] / "scaling_available_governors").split())
        for policy in policies[1:]:
            modes.intersection_update(read(policy / "scaling_available_governors").split())
        if modes and all(read(path) for path in paths):
            result["governor"] = (paths, sorted(modes), None)
    if read(CPU / "boost") in ("0", "1"):
        result["boost"] = ([CPU / "boost"], ["1", "0"], None)
    epb = [path for path in sorted((SYS / "devices/system/cpu").glob("cpu[0-9]*/power/energy_perf_bias"))
           if read(path).isdigit()]
    if epb:
        result["cpu-epb"] = (epb, [str(value) for value in range(16)], None)
    modes = [s.strip("[]") for s in read(ASPM).split()]
    if modes:
        result["aspm"] = ([ASPM], modes, None)
    for hwmon in sorted((SYS / "class/hwmon").glob("hwmon*")):
        # NCT6798 channel 2 is a CPU-temperature-controlled fan candidate.
        # Keep the selection tied to the sensor topology, not the hwmon number.
        if (read(hwmon / "name") != "nct6798"
                or read(hwmon / "pwm2_temp_sel") != "7"
                or read(hwmon / "temp7_label") != "PECI Agent 0"
                or read(hwmon / "pwm2_enable") not in ("1", "5")
                or number(hwmon / "pwm2") is None
                or number(hwmon / "fan2_input") is None
                or not all(number(hwmon / ("pwm2_auto_point{}_temp".format(i))) is not None
                           and number(hwmon / ("pwm2_auto_point{}_pwm".format(i))) is not None
                           for i in range(1, 5))):
            continue
        result["cpu-fan:nct6798:2"] = ([hwmon / "pwm2", hwmon / "pwm2_enable"],
                                       ["auto", "50", "70", "85", "100"], None)
    for pci, (device, hwmon) in gpus().items():
        level = device / "power_dpm_force_performance_level"
        if read(level):
            result["gpu:" + pci] = ([level], GPU_LEVELS, None)
        if hwmon and fan_range(hwmon) and fan_value(hwmon, pci) and number(hwmon / "temp1_input") is not None:
            result["fan:" + pci] = ([], FAN_LEVELS, hwmon)
    for name, device in disks().items():
        scheduler = device / "queue/scheduler"
        choices = [value.strip("[]") for value in read(scheduler).split()]
        if len(choices) > 1:
            result["scheduler:" + name] = ([scheduler], choices, None)
    laptop_mode = VM / "laptop_mode"
    if read(laptop_mode).isdigit():
        result["laptop-mode"] = ([laptop_mode], ["0", "1", "2", "5", "10"], None)
    writeback = [VM / "dirty_writeback_centisecs", VM / "dirty_expire_centisecs"]
    if all(read(path).isdigit() for path in writeback):
        result["dirty-writeback"] = (writeback, ["500", "1000", "1500", "3000", "6000"], None)
    return result


def current(key, paths, hwmon):
    if key == "cpu-fan:nct6798:2":
        pwm, enable = paths
        mode = read(enable)
        duty = number(pwm)
        if mode == "1" and CPU_FAN_AUTO.exists():
            return "auto"
        if mode == "5":
            return "firmware-auto"
        if mode == "1" and duty is not None:
            return str(round(100 * duty / 255))
        return "mode=" + mode if mode else ""
    if hwmon:
        return fan_value(hwmon, key.split(":", 1)[1])
    values = {read(path) for path in paths}
    if key == "aspm" or key.startswith("scheduler:"):
        return next((s[1:-1] for s in next(iter(values)).split()
                     if s.startswith("[") and s.endswith("]")), "")
    return next(iter(values)) if len(values) == 1 else ""


def active_clock(device, clock):
    match = re.search(r"([0-9]+)Mhz\s+\*", read(device / clock), re.IGNORECASE)
    return int(match.group(1)) if match else None


def utilization():
    stats = read(Path("/proc/stat")).splitlines()
    fields = stats[0].split()[1:9] if stats else []
    ticks = [int(value) for value in fields]
    memory = {}
    for line in read(Path("/proc/meminfo")).splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            memory[key] = int(value.split()[0]) * 1024
    clocks = [number(policy / "scaling_cur_freq") for policy in CPU.glob("policy*")]
    clocks = [clock for clock in clocks if clock is not None]
    return {"totalTicks": sum(ticks) if len(ticks) >= 5 else None,
            "idleTicks": sum(ticks[3:5]) if len(ticks) >= 5 else None,
            "memoryTotal": memory.get("MemTotal"),
            "memoryAvailable": memory.get("MemAvailable"),
            "cpuPeakKHz": max(clocks) if clocks else None}


def temperature_risk(value, critical):
    if value is None:
        return 0
    threshold = critical if critical is not None and 50000 <= critical <= 120000 else 95000
    return 2 if value >= threshold else 1 if value >= threshold - 10000 else 0


def telemetry():
    cpu = {}
    cpu_risk = 0
    for hwmon in sorted((SYS / "class/hwmon").glob("hwmon*")):
        name = read(hwmon / "name")
        if name not in ("coretemp", "k10temp", "zenpower"):
            continue
        for path in sorted(hwmon.glob("temp*_input")):
            label = read(path.with_name(path.name.replace("_input", "_label")))
            if label.startswith("Package id") or label in ("Tdie", "Tctl"):
                value = number(path)
                if value is not None:
                    cpu[hwmon.name + " " + label] = value
                    critical = number(path.with_name(path.name.replace("_input", "_crit")))
                    cpu_risk = max(cpu_risk, temperature_risk(value, critical))
        if not any(key.startswith(hwmon.name + " ") for key in cpu):
            value = number(hwmon / "temp1_input")
            if value is not None:
                cpu[hwmon.name + " " + name] = value
                cpu_risk = max(cpu_risk, temperature_risk(value, number(hwmon / "temp1_crit")))
    gpu = []
    for pci, (device, hwmon) in gpus().items():
        temperature = number(hwmon / "temp1_input") if hwmon else None
        critical = number(hwmon / "temp1_crit") if hwmon else None
        gpu.append({"id": pci,
                    "temperature": temperature,
                    "risk": temperature_risk(temperature, critical),
                    "rpm": number(hwmon / "fan1_input") if hwmon else None,
                    "fan": fan_value(hwmon, pci) if hwmon else "",
                    "busy": number(device / "gpu_busy_percent"),
                    "memoryBusy": number(device / "mem_busy_percent"),
                    "vramUsed": number(device / "mem_info_vram_used"),
                    "vramTotal": number(device / "mem_info_vram_total"),
                    "coreMHz": active_clock(device, "pp_dpm_sclk"),
                    "memoryMHz": active_clock(device, "pp_dpm_mclk"),
                    "power": number(hwmon / "power1_average") if hwmon else None})
    settings = {key: current(key, paths, hwmon)
                for key, (paths, _, hwmon) in controls().items()}
    return {"cpu": cpu, "cpuRisk": cpu_risk, "gpu": gpu, "hardwareSettings": settings,
            **utilization(), **disk_telemetry()}



def apply_fan(hwmon, value):
    enable = hwmon / "pwm1_enable"
    if value == "auto":
        write(enable, "2")
        if read(enable) != "2":
            raise ValueError("驱动未确认自动风扇模式")
        return
    pwm = hwmon / "pwm1"
    limits = fan_range(hwmon)
    if not limits:
        raise ValueError("风扇占空比范围不可用")
    low, high = limits
    target = max(low, round(high * int(value) / 100))
    try:
        write(enable, "1")
        write(pwm, str(target))
        deadline = time.monotonic() + 1.2
        while True:
            mode = read(enable)
            actual = number(pwm)
            if (mode == "1" and actual is not None and low <= actual <= high
                    and abs(actual - target) * 100 <= FAN_TOLERANCE_PERCENT * high):
                return
            if time.monotonic() >= deadline:
                raise ValueError("驱动读回模式 {}、PWM {}，目标 PWM {}".format(mode, actual, target))
            time.sleep(0.1)
    except (OSError, ValueError) as error:
        try:
            write(enable, "2")
            if read(enable) != "2":
                raise ValueError("未确认自动模式")
        except (OSError, ValueError) as rollback:
            raise ValueError("风扇控制失败，恢复自动模式也失败：{}".format(rollback))
        raise ValueError("风扇控制失败，已恢复自动：{}".format(error))


def fan_percent(temperature):
    if temperature is None or not 0 <= temperature <= 125000:
        raise ValueError("温度读数不可用")
    for limit, percent in ((50000, 20), (65000, 50), (75000, 70),
                           (85000, 80), (95000, 90)):
        if temperature < limit:
            return percent
    return 100


def cpu_fan_target(temperature):
    return round(255 * fan_percent(temperature) / 100)


def set_cpu_fan_pwm(paths, target):
    pwm, enable = paths
    if read(enable) != "1":
        write(enable, "1")
    if number(pwm) != target:
        write(pwm, str(target))
    actual = number(pwm)
    if read(enable) != "1" or actual is None or abs(actual - target) > 8:
        raise ValueError("驱动未确认风扇设置")


def cpu_fan_fallback():
    if not CPU_FAN_AUTO.exists():
        return
    for hwmon in (SYS / "class/hwmon").glob("hwmon*"):
        if (read(hwmon / "name") == "nct6798"
                and read(hwmon / "pwm2_temp_sel") == "7"
                and read(hwmon / "temp7_label") == "PECI Agent 0"):
            write(hwmon / "pwm2_enable", "5")
            if read(hwmon / "pwm2_enable") != "5":
                raise ValueError("无法恢复主板自动风扇模式")


def update_cpu_fan_auto():
    if not CPU_FAN_AUTO.exists():
        return True
    try:
        control = controls().get("cpu-fan:nct6798:2")
        if not control:
            raise ValueError("CPU 风扇控制器不可用")
        paths = control[0]
        temperature = number(paths[0].parent / "temp7_input")
        set_cpu_fan_pwm(paths, cpu_fan_target(temperature))
    except (OSError, ValueError) as error:
        print("CPU 风扇自动控制失败：{}".format(error), file=sys.stderr, flush=True)
        try:
            cpu_fan_fallback()
        except (OSError, ValueError) as fallback_error:
            print("恢复主板自动风扇模式失败：{}".format(fallback_error), file=sys.stderr, flush=True)
    return True


def set_gpu_fan_auto(pci, hwmon):
    percent = fan_percent(number(hwmon / "temp1_input"))
    limits = fan_range(hwmon)
    if not limits:
        raise ValueError("GPU 风扇占空比范围不可用")
    low, high = limits
    target = max(low, round(high * percent / 100))
    actual = number(hwmon / "pwm1")
    if (read(hwmon / "pwm1_enable") != "1" or actual is None
            or abs(actual - target) * 100 > FAN_TOLERANCE_PERCENT * high):
        apply_fan(hwmon, str(percent))


def gpu_fan_fallback():
    devices = gpus()
    errors = []
    for marker in GPU_FAN_AUTO_DIR.glob("gpu-fan-*-auto"):
        pci = marker.name[len("gpu-fan-"):-len("-auto")]
        hwmon = devices.get(pci, (None, None))[1]
        if not hwmon:
            errors.append(pci + " 设备不可用")
            continue
        try:
            apply_fan(hwmon, "auto")
        except (OSError, ValueError) as error:
            errors.append(pci + " " + str(error))
    if errors:
        raise ValueError("GPU 风扇恢复驱动自动模式失败：" + "；".join(errors))


def update_gpu_fan_auto():
    devices = gpus()
    for marker in GPU_FAN_AUTO_DIR.glob("gpu-fan-*-auto"):
        pci = marker.name[len("gpu-fan-"):-len("-auto")]
        hwmon = devices.get(pci, (None, None))[1]
        try:
            if not hwmon:
                raise ValueError("GPU 风扇设备不可用")
            set_gpu_fan_auto(pci, hwmon)
        except (OSError, ValueError) as error:
            print("GPU 风扇自动控制失败 {}：{}".format(pci, error), file=sys.stderr, flush=True)
            if hwmon:
                try:
                    apply_fan(hwmon, "auto")
                except (OSError, ValueError) as fallback_error:
                    print("GPU 风扇回退失败 {}：{}".format(pci, fallback_error), file=sys.stderr, flush=True)
    return True


def apply(key, value, paths, hwmon):
    if key == "cpu-fan:nct6798:2":
        pwm, enable = paths
        previous_mode = read(enable)
        previous_pwm = read(pwm)
        if previous_mode not in ("1", "5") or not previous_pwm.isdigit():
            raise ValueError("无法读取风扇原始设置")
        try:
            if value == "auto":
                temperature = number(pwm.parent / "temp7_input")
                set_cpu_fan_pwm(paths, cpu_fan_target(temperature))
                CPU_FAN_AUTO.write_text("1\n", encoding="ascii")
                return
            target = round(255 * int(value) / 100)
            set_cpu_fan_pwm(paths, target)
            if CPU_FAN_AUTO.exists():
                CPU_FAN_AUTO.unlink()
        except (OSError, ValueError) as error:
            try:
                if previous_mode == "1":
                    write(enable, "1")
                    write(pwm, previous_pwm)
                else:
                    write(enable, previous_mode)
                if read(enable) != previous_mode:
                    raise ValueError("驱动未确认原始风扇模式")
            except (OSError, ValueError) as restore_error:
                raise ValueError("风扇设置失败：{}；恢复原模式失败：{}".format(error, restore_error))
            raise
        return
    if hwmon:
        pci = key.split(":", 1)[1]
        marker = gpu_fan_marker(pci)
        if value == "auto":
            try:
                set_gpu_fan_auto(pci, hwmon)
                marker.write_text("1\n", encoding="ascii")
            except (OSError, ValueError):
                apply_fan(hwmon, "auto")
                raise
        else:
            apply_fan(hwmon, value)
            if marker.exists():
                marker.unlink()
        return
    changed = []
    try:
        for path in paths:
            previous = current(key, [path], None)
            if not previous:
                raise ValueError("无法读取原值")
            if previous != value:
                write(path, value)
                changed.append((path, previous))
            if current(key, [path], None) != value:
                raise ValueError("驱动未确认设置")
    except (OSError, ValueError):
        failed = []
        for path, previous in reversed(changed):
            try:
                write(path, previous)
                if current(key, [path], None) != previous:
                    failed.append(path.name)
            except OSError:
                failed.append(path.name)
        if failed:
            raise ValueError("设置失败，部分原值未恢复：" + "、".join(failed))
        raise


DDCUTIL = "/usr/bin/ddcutil"
MONITOR_FEATURES = {"brightness": "10", "contrast": "12"}


def run_command(*args, timeout):
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace", timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        raise ValueError("显示器 DDC/CI 操作超时")
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip()
        raise ValueError(message[-400:] or "显示器操作失败")
    return result.stdout


def monitor_buses(path):
    # AMD exposes the DP AUX adapter below the connector as well as a legacy ddc link.
    for adapter in sorted(path.glob("i2c-*")):
        if re.fullmatch(r"i2c-[0-9]{1,5}", adapter.name):
            yield adapter.name[4:]
    adapter = (path / "ddc").resolve().name
    if re.fullmatch(r"i2c-[0-9]{1,5}", adapter):
        yield adapter[4:]


def read_edid(path):
    try:
        edid = (path / "edid").read_bytes()[:128]
    except OSError:
        return b""
    return edid if len(edid) == 128 and edid.startswith(bytes.fromhex("00ffffffffffff00")) else b""


def monitor_name(edid, fallback):
    for offset in (54, 72, 90, 108):
        if edid[offset:offset + 5] == bytes.fromhex("000000fc00"):
            name = edid[offset + 5:offset + 18].split(b"\n", 1)[0].decode("ascii", "replace").strip()
            if name:
                return name
    return fallback


def monitor_input(bus):
    output = run_command(DDCUTIL, "--bus", bus, "--terse", "getvcp", "60", timeout=3)
    match = re.search(r"^VCP 60 SNC x([0-9a-f]{1,2})\s*$", output, re.MULTILINE | re.IGNORECASE)
    return str(int(match[1], 16)) if match and int(match[1], 16) else ""


def input_sources(bus):
    output = run_command(DDCUTIL, "--bus", bus, "capabilities", timeout=5)
    sources = []
    is_input = False
    for line in output.splitlines():
        feature = re.match(r"\s*Feature:\s+([0-9a-f]{2})\b", line, re.IGNORECASE)
        if feature:
            if is_input:
                break
            is_input = feature[1] == "60"
        elif is_input:
            value = re.match(r"\s*([0-9a-f]{2}):", line, re.IGNORECASE)
            if value and int(value[1], 16):
                sources.append(str(int(value[1], 16)))
    return list(dict.fromkeys(sources))


def monitor_levels(bus, code):
    output = run_command(DDCUTIL, "--bus", bus, "--terse", "getvcp", code, timeout=5)
    match = re.search(r"^VCP " + code + r" C (\d+) (\d+)", output, re.MULTILINE)
    if not match:
        return None
    actual, maximum = map(int, match.groups())
    return (actual, maximum) if 0 <= actual <= maximum and maximum > 0 else None


def monitor_controls():
    rows = []
    for path in sorted((SYS / "class/drm").glob("card*-*")):
        if not re.fullmatch(r"card[0-9]+-[A-Za-z0-9-]+", path.name) or read(path / "status") != "connected":
            continue
        port = path.name.split("-", 1)[1]
        edid = read_edid(path)
        name = "{} · {}".format(monitor_name(edid, "显示器"), port)
        buses = [bus for bus in dict.fromkeys(monitor_buses(path)) if os.access("/dev/i2c-" + bus, os.R_OK | os.W_OK)]
        if not edid or not buses:
            rows.append({"title": name, "detail": "无法访问 DDC/CI，请检查显示器设置和 I²C 设备权限"})
            continue
        bus = buses[0]
        current = ""
        for candidate in buses:
            try:
                current = monitor_input(candidate)
            except (OSError, ValueError):
                continue
            bus = candidate
            if current:
                break
        connector = path.name
        edid = edid.hex()
        try:
            sources = input_sources(bus)
        except (OSError, ValueError):
            sources = []
        if sources or current:
            rows.append({"id": ":".join(("monitor", "input", connector, bus, edid)),
                         "title": name + " · 输入源", "options": sources or [current],
                         "current": current})
        else:
            rows.append({"title": name + " · 输入源",
                         "detail": "无法读取输入源，请检查显示器是否启用 DDC/CI"})
        for feature, code in MONITOR_FEATURES.items():
            try:
                levels = monitor_levels(bus, code)
            except (OSError, ValueError):
                continue
            if not levels:
                continue
            actual, maximum = levels
            steps = {str(round(maximum * percent / 100)) for percent in range(10, 101, 10)}
            options = sorted(steps | {str(actual)}, key=int)
            rows.append({"id": ":".join(("monitor", feature, connector, bus, edid)),
                         "title": name + (" · 亮度" if feature == "brightness" else " · 对比度"),
                         "options": options, "current": str(actual), "maximum": maximum})
    return rows


def monitor_target(connector, bus, edid):
    if (not re.fullmatch(r"card[0-9]+-[A-Za-z0-9-]+", connector)
            or not re.fullmatch(r"[0-9]{1,5}", bus)
            or not re.fullmatch(r"[0-9a-f]{256}", edid)):
        raise ValueError("无效的显示器目标")
    path = SYS / "class/drm" / connector
    if read_edid(path).hex() != edid:
        raise ValueError("显示器身份已变化，请刷新后重试")
    return path


def monitor_inputs(keys):
    readings = {}
    for key in keys:
        parts = key.split(":")
        if len(parts) != 5 or parts[:2] != ["monitor", "input"]:
            continue
        try:
            path = monitor_target(*parts[2:])
        except ValueError:
            continue
        for candidate in dict.fromkeys(monitor_buses(path)):
            try:
                current = monitor_input(candidate)
            except (OSError, ValueError):
                continue
            if current:
                readings[key] = current
                break
    return readings


def set_monitor(key, value):
    parts = key.split(":")
    if len(parts) != 5 or parts[0] != "monitor" or not re.fullmatch(r"[0-9]{1,5}", value):
        raise ValueError("无效的显示器设置")
    _, feature, connector, bus, edid = parts
    path = monitor_target(connector, bus, edid)
    if bus not in monitor_buses(path):
        raise ValueError("显示器连接已变化，请刷新后重试")
    if feature == "input":
        if value not in input_sources(bus):
            raise ValueError("显示器未报告此输入源，请刷新后重试")
        monitor_target(connector, bus, edid)
        # Switching away can drop the DDC link before the command can be verified.
        run_command(DDCUTIL, "--bus", bus, "--noverify", "setvcp", "60", value, timeout=8)
        return
    if feature not in MONITOR_FEATURES:
        raise ValueError("无效的显示器设置")
    code = MONITOR_FEATURES[feature]
    if feature == "brightness":
        if not 1 <= int(value) <= 65535:
            raise ValueError("无效的亮度值")
    else:
        levels = monitor_levels(bus, code)
        if not levels or not 1 <= int(value) <= levels[1]:
            raise ValueError("设置超出显示器支持的范围")
        monitor_target(connector, bus, edid)
    run_command(DDCUTIL, "--bus", bus, "--verify", "setvcp", code, value, timeout=8)


def set_hardware(key, value):
    available = controls()
    if key not in available:
        raise ValueError("此设置在当前硬件上不可用")
    paths, options, hwmon = available[key]
    if value not in options:
        raise ValueError("当前驱动不支持这个选项")
    apply(key, value, paths, hwmon)
    return current(key, paths, hwmon)


def active_desktop_admin(bus, sender):
    import dbus

    daemon = bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus")
    uid = int(daemon.GetConnectionUnixUser(sender, dbus_interface="org.freedesktop.DBus"))
    user = pwd.getpwuid(uid)
    if grp.getgrnam("sudo").gr_gid not in os.getgrouplist(user.pw_name, user.pw_gid):
        return False
    login = bus.get_object(LOGIN, "/org/freedesktop/login1")
    sessions = login.ListSessions(dbus_interface=LOGIN + ".Manager", timeout=3)
    for _, owner, _, seat, path in sessions:
        if int(owner) != uid or not seat:
            continue
        session = bus.get_object(LOGIN, path)
        properties = session.GetAll(LOGIN + ".Session",
                                    dbus_interface="org.freedesktop.DBus.Properties", timeout=3)
        if (properties.get("Active") and not properties.get("Remote")
                and properties.get("Type") in ("x11", "wayland")):
            return True
    return False


def serve():
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    if os.geteuid() != 0:
        raise ValueError("硬件服务必须由系统启动")
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()

    class HardwareService(dbus.service.Object):
        @dbus.service.method(SERVICE, in_signature="ss", out_signature="s", sender_keyword="sender")
        def Apply(self, key, value, sender=None):
            try:
                allowed = sender and active_desktop_admin(bus, sender)
            except (dbus.DBusException, KeyError, OSError):
                allowed = False
            if not allowed:
                raise dbus.DBusException("仅当前活动的本地桌面管理员可调控硬件",
                                         name=SERVICE + ".AccessDenied")
            try:
                result = set_hardware(str(key), str(value))
                if key.startswith("fan:"):
                    print("GPU fan {}: requested {}, read back {}".format(key, value, result),
                          file=sys.stderr, flush=True)
                return result
            except (OSError, ValueError) as error:
                print("Hardware apply failed: {}".format(error), file=sys.stderr, flush=True)
                raise dbus.DBusException(str(error), name=SERVICE + ".ApplyFailed")

    GLib.timeout_add_seconds(1, update_cpu_fan_auto)
    GLib.timeout_add_seconds(1, update_gpu_fan_auto)
    update_cpu_fan_auto()
    update_gpu_fan_auto()
    name = dbus.service.BusName(SERVICE, bus=bus, do_not_queue=True)
    server = HardwareService(name, OBJECT)
    try:
        GLib.MainLoop().run()
    finally:
        try:
            try:
                cpu_fan_fallback()
            finally:
                gpu_fan_fallback()
        finally:
            server.remove_from_connection()


def request_hardware(key, value):
    import dbus

    try:
        bus = dbus.SystemBus()
        proxy = bus.get_object(SERVICE, OBJECT, introspect=False)
        return str(proxy.Apply(key, value, dbus_interface=SERVICE, timeout=15))
    except dbus.DBusException as error:
        raise ValueError(error.get_dbus_message() or "无法连接硬件系统服务")


def main(args):
    if args == ["cpu-fan-fallback"]:
        try:
            cpu_fan_fallback()
        finally:
            gpu_fan_fallback()
        return
    if args == ["service"]:
        serve()
        return
    if len(args) == 3 and args[0] == "request":
        result = request_hardware(args[1], args[2])
        if result:
            print(result)
        return
    if args and args[0] == "monitor-inputs":
        print(json.dumps(monitor_inputs(args[1:])))
        return
    if args == ["monitor-list"]:
        print(json.dumps(monitor_controls()))
        return
    if len(args) == 3 and args[0] == "monitor-set":
        set_monitor(args[1], args[2])
        return
    if args == ["telemetry"]:
        print(json.dumps(telemetry()))
        return
    if args == ["list"]:
        print(json.dumps([{"id": key, "options": options,
                           "current": current(key, paths, hwmon)}
                          for key, (paths, options, hwmon) in controls().items()]))
        return
    if len(args) != 3 or args[0] != "set":
        raise ValueError("用法：list | telemetry | set 项目 值")
    if os.geteuid() != 0:
        raise ValueError("写入设置需要管理员授权")
    set_hardware(*args[1:])


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
