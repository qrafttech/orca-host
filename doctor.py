#!/usr/bin/env python3
# What slows this host down, in plain words. Deterministic: reads the kernel's counters twice, WINDOW seconds apart,
# and applies the thresholds below; no model, no network beyond the Docker socket. It reads
#   /proc/pressure/{cpu,memory,io}   how long tasks waited, the kernel's own measure of "slow" (PSI)
#   /proc/diskstats                  per disk: latency (await), busy time (util), throughput
#   /proc/stat, meminfo, vmstat      CPU (iowait, steal), memory available, OOM kills since boot
#   /proc/<pid>/{stat,task/*/io,cgroup}  each process's CPU, memory, disk I/O, and its container
#   /sys/fs/cgroup/.../docker-<id>   each container's CPU, memory, I/O per disk, and how long it waited on I/O
#   the kernel log (dmesg)           recent OOM kills: what was killed, in which container
#   the Docker socket                container names, which one mounts /home/orca, compose projects
# Usage, from any Orca terminal (`make doctor` from the laptop):
#   doctor            the report as text, the verdict first
#   doctor --json     the same as JSON
# A container sees its own processes only: run in one, the command runs itself again in a throwaway container of
# the same image with the host's view, read-only (its PID namespace and cgroups, CAP_SYS_PTRACE for other users'
# /proc/<pid>/io, CAP_SYSLOG for the kernel log), and is gone once it has printed. Without the Docker socket, it
# reports what it can see and says what it could not.
import datetime
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time

WINDOW = 3.0  # seconds between the two samples
# (warn, bad). A pressure is the share of time at least one task waited, the worse of the last 10 seconds and the
# last minute. Memory available and its threshold are a share of RAM, low is bad.
T = {
    "io_pressure": (5, 15),       # % of time a task waited on a disk
    "cpu_pressure": (10, 25),     # % of time a task waited for a CPU
    "memory_pressure": (1, 10),   # % of time a task waited for memory to be freed
    "memory_available": (20, 10),  # % of RAM available
    "steal": (5, 15),             # % of CPU time the provider gave to other machines
    "disk_latency": (10, 50),     # ms per disk operation over the window, when the disk did 20 operations or more
    "disk_used": (80, 90),        # % of a filesystem used (filesystems of 1 GB or more)
    "oom_hours": (24, 1),         # an OOM kill less than this many hours ago
}
LEVELS = ("ok", "warn", "bad")
AGENTS = ("claude", "codex", "gemini", "opencode")
INTERPRETERS = ("node", "python", "python3", "ruby", "bun", "deno", "java", "sh", "bash")
DOCKER = "/var/run/docker.sock"
CLK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
ID = re.compile(r"docker[-/]([0-9a-f]{64})")


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def has_host_view():
    """PID 1 in another mount namespace: it is the host's init, and this process sees the host."""
    return read("/proc/1/mountinfo") not in (None, read("/proc/self/mountinfo"))


def level(value, key):
    warn, bad = T[key]
    if warn > bad:  # low is bad
        return 2 if value <= bad else 1 if value <= warn else 0
    return 2 if value >= bad else 1 if value >= warn else 0


# --- the kernel's counters ---------------------------------------------------------------------------------------

def pressure():
    out = {}
    for res in ("cpu", "memory", "io"):
        text = read(f"/proc/pressure/{res}")
        if text is None:
            continue
        out[res] = {}
        for line in text.splitlines():
            kind, *pairs = line.split()
            vals = dict(p.split("=") for p in pairs)
            out[res][kind] = {k: float(vals[k]) for k in ("avg10", "avg60", "avg300")}
    return out


def worst(p, res):
    """The worse of the last 10 s and the last minute, with the span it covers."""
    s = p.get(res, {}).get("some")
    if not s:
        return 0.0, "last minute"
    return (s["avg10"], "last 10 seconds") if s["avg10"] > s["avg60"] else (s["avg60"], "last minute")


def cpu_times():
    v = [int(x) for x in read("/proc/stat").splitlines()[0].split()[1:9]]
    return v  # user nice system idle iowait irq softirq steal


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, v = line.split(":")
        m[k] = int(v.split()[0]) * 1024
    return m


def diskstats():
    out = {}
    for line in read("/proc/diskstats").splitlines():
        f = line.split()
        out[f[2]] = {"dev": f"{f[0]}:{f[1]}", "rd": int(f[3]), "rsec": int(f[5]), "rms": int(f[6]), "wr": int(f[7]),
                     "wsec": int(f[9]), "wms": int(f[10]), "ticks": int(f[12]), "queue": int(f[13])}
    return out


def disk_of(dev):
    """The whole disk a major:minor belongs to: sda for 8:1."""
    path = os.path.realpath(f"/sys/dev/block/{dev}")
    if os.path.exists(os.path.join(path, "partition")):
        path = os.path.dirname(path)
    return os.path.basename(path) if os.path.exists(path) else None


def host_mounts():
    """Block-device filesystems of the host (its mount namespace, through PID 1): (major:minor, mount point)."""
    seen, out = set(), []
    text = read("/proc/1/mountinfo") or read("/proc/self/mountinfo") or ""
    for line in sorted(text.splitlines(), key=lambda x: len(x.split()[4])):
        f = line.split()
        dev, point = f[2], f[4]
        if dev.startswith("0:") or dev in seen:
            continue
        seen.add(dev)
        out.append((dev, point.replace("\\040", " ")))
    return out


def processes():
    out = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        stat = read(f"/proc/{pid}/stat")
        if not stat:
            continue
        rest = stat[stat.rindex(")") + 2:].split()
        p = {"comm": stat[stat.index("(") + 1:stat.rindex(")")], "state": rest[0],
             "cpu": int(rest[11]) + int(rest[12]), "rss": int(rest[21]) * PAGE, "io": None, "id": None}
        p["io"] = thread_io(pid)
        m = ID.search(read(f"/proc/{pid}/cgroup") or "")
        p["id"] = m.group(1) if m else None
        out[int(pid)] = p
    return out


def thread_io(pid):
    """Bytes read from and written to storage by a process's live threads. Not /proc/<pid>/io: that one adds the
    lifetime I/O of every child the process reaped, so a shell would show at once all its commands ever did."""
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return None
    total = None
    for tid in tids:
        text = read(f"/proc/{pid}/task/{tid}/io")
        if text:
            v = dict(line.split(": ") for line in text.splitlines())
            r, w = total or (0, 0)
            total = (r + int(v["read_bytes"]), w + int(v["write_bytes"]))
    return total


def label(pid, comm):
    """A readable name: the program, and the script for an interpreter (`node vite.js`), never the arguments."""
    argv = (read(f"/proc/{pid}/cmdline") or "").split("\0")
    # a program that rewrites its title (Chromium) puts its whole command line in argv[0]
    exe = os.path.basename(argv[0].split(" ")[0]).rstrip(":") if argv[0] else comm
    if exe.split("-")[0] in INTERPRETERS or exe.rstrip("0123456789.") in INTERPRETERS:
        script = next((a for a in argv[1:] if a and not a.startswith("-")), None)
        if script:
            exe += " " + os.path.basename(script)
    return exe[:48]


def where(pid):
    """The checkout a process works in, relative to /home/orca."""
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None
    if not cwd.startswith("/home/orca/"):
        return None
    parts = cwd[len("/home/orca/"):].split("/")
    if parts[:2] == ["orca", "workspaces"] and len(parts) >= 4:
        return "/".join(parts[2:4])
    return None if parts[0].startswith(".") or parts[:2] == ["orca", "workspaces"] else parts[0]


# --- containers -------------------------------------------------------------------------------------------------

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(DOCKER)


def docker(path):
    c = UnixHTTP("docker")
    try:
        c.request("GET", path)
        return json.loads(c.getresponse().read())
    finally:
        c.close()


def cgroup(cid):
    for d in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope", f"/sys/fs/cgroup/docker/{cid}"):
        if os.path.isdir(d):
            return d
    return None


def cgroup_sample(d):
    s = {"cpu": 0, "mem": 0, "io": {}, "io_wait": 0.0, "oom": 0}
    for line in (read(f"{d}/cpu.stat") or "").splitlines():
        if line.startswith("usage_usec "):
            s["cpu"] = int(line.split()[1])
    s["mem"] = int(read(f"{d}/memory.current") or 0)
    for line in (read(f"{d}/io.stat") or "").splitlines():
        dev, *pairs = line.split()
        v = dict(p.split("=") for p in pairs)
        s["io"][dev] = (int(v.get("rbytes", 0)), int(v.get("wbytes", 0)))
    for line in (read(f"{d}/io.pressure") or "").splitlines():
        if line.startswith("some "):
            v = dict(p.split("=") for p in line.split()[1:])
            s["io_wait"] = max(float(v["avg10"]), float(v["avg60"]))
    for line in (read(f"{d}/memory.events") or "").splitlines():
        if line.startswith("oom_kill "):
            s["oom"] = int(line.split()[1])
    return s


# --- the kernel log ---------------------------------------------------------------------------------------------

def kernel_ooms(names, now):
    """OOM kills in the kernel log of the last oom_hours[0] hours, newest first. None if the log is not readable."""
    try:
        out = subprocess.run(["dmesg", "--time-format", "iso"], capture_output=True, text=True, timeout=5,
                             check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    kills = []
    for line in out.stdout.splitlines():
        if "oom-kill:" not in line:
            continue
        stamp, _, msg = line.partition(" ")
        try:
            at = datetime.datetime.fromisoformat(stamp.replace(",", "."))
        except ValueError:
            continue
        hours = (now - at).total_seconds() / 3600
        if hours > T["oom_hours"][0]:
            continue
        task = re.search(r"task=([^,]+)", msg)
        m = ID.search(msg.split("task_memcg=")[-1])
        cid = m.group(1) if m else None
        kills.append({"at": at.isoformat(timespec="seconds"), "minutes_ago": round(hours * 60),
                      "process": task.group(1) if task else "?",
                      "container": names.get(cid, cid[:12] + " (gone)") if cid else "host",
                      "cause": "the host ran out of memory" if "global_oom" in msg else "its container's memory limit"})
    return kills[::-1]


# --- the diagnosis ----------------------------------------------------------------------------------------------

def mb(b):
    return round(b / 1e6, 1)


def gb(b):
    return round(b / 1e9, 1)


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def diagnose():
    now = datetime.datetime.now(datetime.UTC)
    limits = []
    try:
        listed = docker("/containers/json")
    except (OSError, ValueError, http.client.HTTPException):
        listed = []
        limits.append("no Docker socket: no container names")
    # the throwaway container this runs in is not part of the host's load
    own = re.search(r"[0-9a-f]{64}", read("/proc/self/cgroup") or "")
    listed = [c for c in listed if not own or c["Id"] != own.group(0)]
    names = {c["Id"]: c["Names"][0].lstrip("/") for c in listed}
    # the container that mounts /home/orca (orca-host: the agents), and where that home is on the host
    home_cid, home_src = next(((c["Id"], m["Source"]) for c in listed for m in c.get("Mounts", [])
                               if m.get("Destination") == "/home/orca"), (None, None))
    try:
        docker_root = docker("/info").get("DockerRootDir") if listed else None
    except (OSError, ValueError, http.client.HTTPException):
        docker_root = None
    groups = {cid: cgroup(cid) for cid in names}
    if names and not any(groups.values()):
        limits.append("the containers' cgroups are not visible: no per-container CPU, memory and I/O")

    # two samples, WINDOW seconds apart: the disks and the cgroups back to back, so their rates cover the same time
    t0 = time.monotonic()
    c0, d0 = cpu_times(), diskstats()
    g0 = {cid: cgroup_sample(d) for cid, d in groups.items() if d}
    p0 = processes()
    time.sleep(WINDOW)
    dt = time.monotonic() - t0
    c1, d1 = cpu_times(), diskstats()
    g1 = {cid: cgroup_sample(d) for cid, d in groups.items() if d}
    p1 = processes()
    if not any(p["io"] for p in p1.values() if p["comm"] != "doctor"):
        limits.append("other users' /proc/<pid>/io is not readable: no per-process disk I/O")
    host_view = has_host_view()
    if not host_view:
        limits.append("not in the host's PID namespace: only this container's processes and mounts")

    psi = pressure()
    if not psi:
        limits.append("no /proc/pressure: this kernel does not report pressure")

    # CPU
    dc = [b - a for a, b in zip(c0, c1, strict=True)]
    total = sum(dc) or 1
    load = [float(x) for x in read("/proc/loadavg").split()[:3]]
    cpu = {"cores": os.cpu_count(), "load": load, "busy_pct": round(100 * (total - dc[3] - dc[4]) / total, 1),
           "iowait_pct": round(100 * dc[4] / total, 1), "steal_pct": round(100 * dc[7] / total, 1)}

    # memory
    m = meminfo()
    vm = dict(line.split() for line in read("/proc/vmstat").splitlines())
    memory = {"total_gb": gb(m["MemTotal"]), "available_gb": gb(m["MemAvailable"]),
              "available_pct": round(100 * m["MemAvailable"] / m["MemTotal"], 1),
              "swap_used_gb": gb(m.get("SwapTotal", 0) - m.get("SwapFree", 0)),
              "oom_kills_since_boot": int(vm.get("oom_kill", 0))}
    ooms = kernel_ooms(names, now)
    if ooms is None:
        limits.append("the kernel log is not readable: OOM kills counted, not named")
    memory["oom_recent"] = ooms or []

    # disks: the whole disks holding a filesystem, what each holds, and how they did over the window
    mounts = host_mounts()

    def mount_of(path):
        best = max((pt for _, pt in mounts if path == pt or path.startswith(pt.rstrip("/") + "/")), key=len,
                   default=None)
        return next((dev for dev, pt in mounts if pt == best), None)

    home_dev = mount_of(home_src) if home_src and host_view else mount_of("/home/orca")
    docker_dev = mount_of(docker_root) if docker_root and host_view else None
    home_pid = next((pid for pid, p in p1.items() if home_cid and p["id"] == home_cid), None)

    def measurable(dev, point):
        """A path on that filesystem this process may stat. The host's own /proc/1/root is refused under Docker's
        AppArmor profile; the Docker root is this container's / (overlay reports its upper filesystem), and the home
        is seen through a process of the container that mounts it."""
        if not host_view:
            yield point
            return
        yield "/proc/1/root" + point
        if dev == docker_dev:
            yield "/"
        if dev == home_dev and home_pid:
            yield f"/proc/{home_pid}/root/home/orca"

    holds, filesystems = {}, []
    for dev, point in mounts:
        disk = disk_of(dev)
        if not disk:
            continue
        holds.setdefault(disk, []).append(point)
        for path in measurable(dev, point):
            try:
                st = os.statvfs(path)
            except OSError:
                continue
            size = st.f_blocks * st.f_frsize
            if size:
                filesystems.append({"mount": point, "disk": disk, "size_gb": gb(size),
                                    "free_gb": gb(st.f_bavail * st.f_frsize),
                                    "used_pct": round(100 * (size - st.f_bfree * st.f_frsize) / size, 1),
                                    "home": dev == home_dev})
            break
    home_disk = disk_of(home_dev) if home_dev else None
    root_disk = next((disk_of(dev) for dev, pt in mounts if pt == "/"), None)
    devname = {}
    disks = []
    for name, a in d0.items():
        if name not in holds or name not in d1:
            continue
        b = d1[name]
        devname[a["dev"]] = name
        ops = (b["rd"] - a["rd"]) + (b["wr"] - a["wr"])
        busy_ms = (b["rms"] - a["rms"]) + (b["wms"] - a["wms"])
        r, w = b["rd"] - a["rd"], b["wr"] - a["wr"]
        boot_ops = b["rd"] + b["wr"]
        disks.append({
            "disk": name, "holds": holds[name],
            "role": "home" if name == home_disk else "boot" if name == root_disk else None,
            "ops_per_s": round(ops / dt, 1),
            "await_ms": round(busy_ms / ops, 1) if ops else None,
            "read_await_ms": round((b["rms"] - a["rms"]) / r, 1) if r else None,
            "write_await_ms": round((b["wms"] - a["wms"]) / w, 1) if w else None,
            "util_pct": round(min(100.0, 100 * (b["ticks"] - a["ticks"]) / (dt * 1000)), 1),
            "queue": round((b["queue"] - a["queue"]) / (dt * 1000), 2),
            "read_mb_s": mb((b["rsec"] - a["rsec"]) * 512 / dt), "write_mb_s": mb((b["wsec"] - a["wsec"]) * 512 / dt),
            "await_since_boot_ms": round((b["rms"] + b["wms"]) / boot_ops, 1) if boot_ops else None,
            "_wait": busy_ms, "_ops": ops, "_boot_wait": b["rms"] + b["wms"],
        })

    # processes
    procs = []
    for pid, b in p1.items():
        a = p0.get(pid)
        cpu_pct = 100 * (b["cpu"] - (a["cpu"] if a else 0)) / CLK / dt
        io = 0
        if b["io"]:  # a thread that ended takes its counters with it: never below zero
            io = max(0, sum(b["io"]) - (sum(a["io"]) if a and a["io"] else 0))
        procs.append({"pid": pid, "comm": b["comm"], "state": b["state"], "cpu_pct": round(cpu_pct, 1),
                      "mem_gb": gb(b["rss"]), "io_mb_s": mb(io / dt), "_id": b["id"]})

    def named(p):
        p = dict(p)
        p["process"] = label(p["pid"], p["comm"])
        p["container"] = names.get(p["_id"], "host") if p["_id"] else "host" if host_view else "this container"
        w = where(p["pid"])
        if w:
            p["worktree"] = w
        return {k: v for k, v in p.items() if not k.startswith("_") and k != "comm"}

    top = {
        "cpu": [named(p) for p in sorted(procs, key=lambda p: -p["cpu_pct"])[:5] if p["cpu_pct"] >= 1],
        "memory": [named(p) for p in sorted(procs, key=lambda p: -p["mem_gb"])[:5]],
        "io": [named(p) for p in sorted(procs, key=lambda p: -p["io_mb_s"])[:5] if p["io_mb_s"] >= 0.1],
        # uninterruptible sleep: waiting on a disk, right now
        "waiting_on_disk": [named(p) for p in procs if p["state"] == "D"][:10],
    }

    # containers
    containers = []
    for cid, name in names.items():
        a, b = g0.get(cid), g1.get(cid)
        if not (a and b):
            continue
        per_disk = {}
        for dev, (rb, wb) in b["io"].items():
            ra, wa = a["io"].get(dev, (0, 0))
            disk = devname.get(dev) or disk_of(dev) or dev
            per_disk[disk] = {"read_mb_s": mb((rb - ra) / dt), "write_mb_s": mb((wb - wa) / dt)}
        containers.append({"container": name, "home": cid == home_cid,
                           "cpu_pct": round((b["cpu"] - a["cpu"]) / 1e4 / dt, 1),
                           "mem_gb": gb(b["mem"]), "io_wait_pct": b["io_wait"], "oom_kills": b["oom"],
                           "disks": {d: v for d, v in per_disk.items() if v["read_mb_s"] or v["write_mb_s"]}})
    containers.sort(key=lambda c: -(sum(v["read_mb_s"] + v["write_mb_s"] for v in c["disks"].values())
                                    + c["cpu_pct"] / 100 + c["io_wait_pct"] / 10))

    # agents, the worktrees they work in, and the stacks the worktrees run
    agents = [p for p in procs if p["comm"] in AGENTS]
    worktrees = sorted({w for w in (where(p["pid"]) for p in agents) if w})
    stacks = {c["Labels"].get("com.docker.compose.project") for c in listed
              if c.get("Labels", {}).get("com.docker.compose.project.working_dir", "").startswith("/home/orca/")}
    activity = {"agents": len(agents), "by_kind": {k: sum(p["comm"] == k for p in agents) for k in AGENTS
                                                   if any(p["comm"] == k for p in agents)},
                "worktrees_with_an_agent": worktrees, "stacks": len(stacks), "containers": len(listed)}

    report = {"host": socket.gethostname(), "at": now.isoformat(timespec="seconds"),
              "window_s": round(dt, 1), "pressure": psi, "cpu": cpu, "memory": memory, "disks": disks,
              "filesystems": filesystems, "processes": top, "containers": containers, "activity": activity,
              "thresholds": {k: {"warn": v[0], "bad": v[1]} for k, v in T.items()}, "limits": limits}
    report["findings"] = findings(report)
    report["verdict"] = report["findings"][0] if report["findings"] else ok_verdict(report)
    for d in disks:
        del d["_wait"], d["_ops"], d["_boot_wait"]
    return report


def disk_label(d):
    if d["role"] == "home":
        return f"the disk of /home/orca ({d['disk']})"
    if d["role"] == "boot":
        return f"the boot disk ({d['disk']})"
    return f"the disk {d['disk']} ({', '.join(d['holds'])})"


def who(p):
    s = f"{p['process']} in {p['container']}"
    if p.get("worktree"):
        s += f", worktree {p['worktree']}"
    return s


def io_user(report, d):
    """The biggest user of a disk over the window, by bytes: a container, and its busiest process when that container's
    traffic is mostly on this disk (a process's counters do not say which disk). Then how much of the disk's traffic
    comes from no container at all: the kernel's own writes, such as the filesystem's journal."""
    disk = d["disk"]
    total = d["read_mb_s"] + d["write_mb_s"]
    rate = {c["container"]: sum(c["disks"].get(disk, {}).values()) for c in report["containers"]}
    if not rate:  # no cgroups in sight: the busiest process, whatever its disk
        top = report["processes"]["io"]
        return f"{who(top[0])} ({top[0]['io_mb_s']} MB/s, all disks)" if top else None
    if total < 0.1:
        return None
    name = max(rate, key=rate.get)
    if not rate[name]:
        return f"no container; its {total:.1f} MB/s come from the kernel's own writes, such as the filesystem's journal"
    c = next(c for c in report["containers"] if c["container"] == name)
    s = name
    if rate[name] >= 0.5 * sum(sum(v.values()) for v in c["disks"].values()):
        inside = next((p for p in report["processes"]["io"] if p["container"] == name), None)
        if inside:
            s = f"{inside['process']} in {name}"
            if inside.get("worktree"):
                s += f", worktree {inside['worktree']}"
    s += f", {min(rate[name], total):.1f} of the disk's {total:.1f} MB/s"
    outside = total - sum(rate.values())
    if outside > total / 2:
        s += f"; {outside:.1f} MB/s come from no container, the kernel's own writes such as the filesystem's journal"
    return s


def latency_note(d, disks):
    s = f"{d['disk']} takes {d['await_ms']} ms per operation now" if d["_ops"] >= 20 else f"{d['disk']} takes"
    s += f"{',' if d['_ops'] >= 20 else ''} {d['await_since_boot_ms']} ms on average since boot"
    boot = next((x for x in disks if x["role"] == "boot" and x is not d), None)
    if boot and boot["await_since_boot_ms"] is not None:
        s += f" (the boot disk, {boot['disk']}: {boot['await_since_boot_ms']} ms)"
    return s


def findings(r):
    out = []

    def add(lvl, area, text, ratio, kind=1):
        """kind: 2 a pressure, what slows the host now; 1 a symptom; 0 capacity or a past event. Worst level first,
        then kind, then how far past its bad threshold."""
        if lvl:
            out.append({"level": LEVELS[lvl], "area": area, "text": text, "_rank": (lvl, kind, ratio)})

    disks = r["disks"]
    # disk I/O: who waits, on which disk, and who uses it
    io, span = worst(r["pressure"], "io")
    if disks:
        # the disk where requests spent the most time: over the window if it saw a disk at work (10% busy),
        # else since boot, the window being too quiet to say
        seen = max(x["util_pct"] for x in disks) >= 10
        d = max(disks, key=lambda x: x["_wait"] if seen else x["_boot_wait"])
        lvl = level(io, "io_pressure")
        if lvl:
            text = (f"Slow because of {disk_label(d)}: tasks waited on disk I/O {io:.0f}% of the time ({span}), "
                    f"and {latency_note(d, disks)}")
            if d["util_pct"] >= 50:
                text += f"; it is busy {d['util_pct']:.0f}% of the time"
            user = io_user(r, d) if d["util_pct"] >= 10 else None
            text += f". Biggest user: {user}." if user else "."
            home = next((c for c in r["containers"] if c["home"]), None)
            if home and level(home["io_wait_pct"], "io_pressure"):
                text += (f" The agents ({home['container']}) spend {home['io_wait_pct']:.0f}% of their time "
                         "waiting on disk.")
            waiting = r["processes"]["waiting_on_disk"]
            if waiting:
                text += f" {len(waiting)} process{'es' if len(waiting) > 1 else ''} stuck on a disk right now."
            add(lvl, "disk", text, io / T["io_pressure"][1], 2)
        for d in disks:
            if d["_ops"] >= 20 and d["await_ms"] is not None:
                lvl = level(d["await_ms"], "disk_latency")
                if lvl and not (out and out[-1]["area"] == "disk" and d["disk"] in out[-1]["text"]):
                    add(lvl, "disk", f"{disk_label(d)[0].upper() + disk_label(d)[1:]} is slow: "
                        f"{d['await_ms']} ms per operation over the last few seconds.",
                        d["await_ms"] / T["disk_latency"][1])
    # CPU
    p, span = worst(r["pressure"], "cpu")
    lvl = level(p, "cpu_pressure")
    if lvl:
        top = r["processes"]["cpu"]
        text = (f"Slow because the CPU is saturated: tasks waited for a CPU {p:.0f}% of the time ({span}), "
                f"load {r['cpu']['load'][0]} on {r['cpu']['cores']} cores.")
        if top:
            text += f" Biggest user: {who(top[0])}, {top[0]['cpu_pct']:.0f}% of a core."
        add(lvl, "cpu", text, p / T["cpu_pressure"][1], 2)
    lvl = level(r["cpu"]["steal_pct"], "steal")
    add(lvl, "cpu", f"The machine gets less CPU than it pays for: the provider gave {r['cpu']['steal_pct']:.0f}% "
        "of its CPU time to other machines.", r["cpu"]["steal_pct"] / T["steal"][1])
    # memory
    mem = r["memory"]
    top = r["processes"]["memory"]
    biggest = f" Biggest user: {who(top[0])}, {top[0]['mem_gb']} GB." if top else ""
    p, span = worst(r["pressure"], "memory")
    lvl = level(p, "memory_pressure")
    add(lvl, "memory", f"Slow because memory is short: tasks waited for memory {p:.0f}% of the time ({span}), "
        f"{mem['available_gb']} GB available of {mem['total_gb']} GB.{biggest}", p / T["memory_pressure"][1], 2)
    # memory available, when no task waits for memory yet: the pressure finding above says it already
    lvl = level(mem["available_pct"], "memory_available") if not lvl else 0
    add(lvl, "memory", f"Memory is running out: {mem['available_gb']} GB available of {mem['total_gb']} GB "
        f"({mem['available_pct']:.0f}%).{biggest}", T["memory_available"][1] / max(mem["available_pct"], 1))
    if mem["oom_recent"]:
        last = mem["oom_recent"][0]
        n = len(mem["oom_recent"])
        mins = last["minutes_ago"]
        lvl = 2 if mins < 60 * T["oom_hours"][1] else 1
        ago = (plural(mins, "minute") if mins < 60 else plural(round(mins / 60), "hour")) + " ago"
        add(lvl, "memory", f"Memory ran out: the kernel killed {n} process{'es' if n > 1 else ''} in the last "
            f"{T['oom_hours'][0]} hours, the last one {ago} ({last['process']} in {last['container']}, "
            f"{last['cause']}).", 1.0, 0)
    # disk space
    for f in r["filesystems"]:
        if f["size_gb"] < 1:
            continue
        lvl = level(f["used_pct"], "disk_used")
        add(lvl, "space", f"{f['mount']} ({f['disk']}) is {f['used_pct']:.0f}% full: {f['free_gb']} GB left.",
            f["used_pct"] / T["disk_used"][1], 0)
    out.sort(key=lambda x: x["_rank"], reverse=True)
    for x in out:
        del x["_rank"]
    return out


def ok_verdict(r):
    io, cpu, mem = (worst(r["pressure"], k)[0] for k in ("io", "cpu", "memory"))
    return {"level": "ok", "area": None,
            "text": f"Nothing slows the host down: tasks waited on disk I/O {io:.0f}%, for a CPU {cpu:.0f}% and for "
                    f"memory {mem:.0f}% of the time, and {r['memory']['available_gb']} GB of memory is available."}


# --- output -----------------------------------------------------------------------------------------------------

def text(r):
    out = [f"{r['verdict']['level'].upper()}  {r['verdict']['text']}", ""]
    for f in r["findings"][1:]:
        out.append(f"{f['level'].upper()}  {f['text']}")
    if len(r["findings"]) > 1:
        out.append("")
    out.append(f"{r['host']}, {r['at']}, sampled over {r['window_s']} s")
    out.append("pressure, % of time a task waited (10 s / 1 min / 5 min):")
    for res, kinds in r["pressure"].items():
        out.append(f"  {res:7}" + "".join(f"  {k} {v['avg10']:5.1f} {v['avg60']:5.1f} {v['avg300']:5.1f}"
                                          for k, v in kinds.items() if k == "some" or res != "cpu"))
    c = r["cpu"]
    out.append(f"cpu: {c['busy_pct']}% busy, iowait {c['iowait_pct']}%, steal {c['steal_pct']}%, "
               f"load {' '.join(map(str, c['load']))} on {c['cores']} cores")
    m = r["memory"]
    out.append(f"memory: {m['available_gb']} GB available of {m['total_gb']} GB, swap used {m['swap_used_gb']} GB, "
               f"{m['oom_kills_since_boot']} OOM kills since boot")
    for k in m["oom_recent"][:5]:
        out.append(f"  OOM {k['at']}  {k['process']} in {k['container']}: {k['cause']}")
    out.append("disks (now / since boot):")
    for d in r["disks"]:
        out.append(f"  {d['disk']:8} {d['await_ms'] if d['await_ms'] is not None else '-':>6} ms  "
                   f"(boot {d['await_since_boot_ms']} ms)  busy {d['util_pct']}%  {d['ops_per_s']} op/s  "
                   f"r {d['read_mb_s']} w {d['write_mb_s']} MB/s  {', '.join(d['holds'])}"
                   + ("  <- /home/orca" if d["role"] == "home" else ""))
    out.append("filesystems:")
    for f in r["filesystems"]:
        out.append(f"  {f['mount']:20} {f['disk']:6} {f['used_pct']:5.1f}% used, {f['free_gb']} GB free of "
                   f"{f['size_gb']} GB" + ("  <- /home/orca" if f["home"] else ""))
    for k, title, fmt in (("cpu", "top CPU", "{cpu_pct}% of a core"), ("memory", "top memory", "{mem_gb} GB"),
                          ("io", "top disk I/O", "{io_mb_s} MB/s"), ("waiting_on_disk", "stuck on a disk now", "")):
        rows = r["processes"][k]
        if rows:
            out.append(f"{title}:")
            out += [f"  {fmt.format(**p):>16}  {who(p)}" for p in rows]
    out.append("containers (CPU, memory, disk I/O, % of time waiting on disk):")
    for c in r["containers"][:10]:
        io = ", ".join(f"{d} r {v['read_mb_s']} w {v['write_mb_s']} MB/s" for d, v in c["disks"].items())
        out.append(f"  {c['container'][:44]:44} {c['cpu_pct']:6.1f}% {c['mem_gb']:5.1f} GB  "
                   f"wait {c['io_wait_pct']:4.1f}%  {io}".rstrip())
    a = r["activity"]
    out.append(f"activity: {a['agents']} agents in {len(a['worktrees_with_an_agent'])} worktrees, "
               f"{plural(a['stacks'], 'worktree compose stack')}, {a['containers']} containers")
    for lim in r["limits"]:
        out.append(f"limit: {lim}")
    return "\n".join(out) + "\n"


def relaunch(args):
    """This command again, in a throwaway container of this container's own image, with the host's view. Its exit
    code; None when there is no container to start from or Docker cannot start one."""
    m = re.search(r"/containers/([0-9a-f]{64})/", read("/proc/self/mountinfo") or "")
    if not m or os.environ.get("DOCTOR_HOST_VIEW"):
        return None
    try:
        image = docker(f"/containers/{m.group(1)}/json")["Image"]
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None
    cmd = ["docker", "run", "--rm", "--pid", "host", "--cgroupns", "host", "--network", "none",
           "--hostname", socket.gethostname(), "--cap-add", "SYS_PTRACE", "--cap-add", "SYSLOG",
           "-v", f"{DOCKER}:{DOCKER}:ro", "-e", "DOCTOR_HOST_VIEW=1", "--entrypoint", "doctor", image, *args]
    try:
        code = subprocess.run(cmd, check=False).returncode
    except OSError:
        return None
    return None if code == 125 else code  # 125: docker could not start it


if __name__ == "__main__":
    args = sys.argv[1:]
    if args not in ([], ["--json"]):
        sys.exit("usage: doctor [--json]")
    code = None if has_host_view() else relaunch(args)
    if code is not None:
        sys.exit(code)
    report = diagnose()
    sys.stdout.write(json.dumps(report, indent=2) + "\n" if args else text(report))
