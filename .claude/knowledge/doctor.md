# Doctor: what slows a host down

Beszel draws curves of what the host uses. The doctor answers a different question, "what is slow, and why", in one sentence, then the detail. It is a command of the image, `doctor` (`doctor.py`):

| | |
|---|---|
| `doctor` | from any Orca terminal: the verdict first, then the detail |
| `doctor --json` | the same, for an agent: `verdict` is the answer, `findings` the rest |
| `make doctor` | the same, from the laptop |

Each run takes about four seconds. No model, no history, nothing stored, nothing left running: the same counters give the same verdict.

## What it reads

The kernel's counters, twice, three seconds apart:

- **Pressure** (`/proc/pressure/{cpu,memory,io}`, PSI): the share of time at least one task waited for a CPU, for memory, for a disk. This is the kernel's own measure of "slow", and the one the verdict starts from. Load and CPU usage say how busy the host is; pressure says whether anything waited.
- **Disks** (`/proc/diskstats`): per whole disk, latency (`await`, ms per operation), busy time (`util`), operations and throughput, now and on average since boot. Each disk is named by what it holds, from the host's mount table: the boot disk holds `/`, the disk of `/home/orca` holds the home of the container that mounts it.
- **Memory** (`/proc/meminfo`, `/proc/vmstat`): memory available, swap, OOM kills since boot; and the kernel log for the recent ones, which name the process and its container.
- **Processes** (`/proc/<pid>/{stat,task/*/io,cgroup,cwd}`): CPU, memory and disk I/O of each, its container, and the worktree it works in. The I/O is that of its live threads: `/proc/<pid>/io` would add the lifetime I/O of every child it reaped, and a shell would show at once all its commands ever did. Names are the program and, for an interpreter, its script (`node vite.js`): never the arguments, which can hold secrets.
- **Containers** (their cgroups): CPU, memory, I/O per disk, and how long each waited on a disk (its own `io.pressure`).
- **Activity**: the agents running (`claude`, `codex`, ...), the worktrees they are in, the compose stacks started from `/home/orca`.

## Thresholds and rules

A finding is *warn* or *bad* past these thresholds. A pressure is the worse of the last 10 seconds and the last minute.

| Measure | Warn | Bad |
|---|---|---|
| tasks waiting on a disk, % of time | 5 | 15 |
| tasks waiting for a CPU, % of time | 10 | 25 |
| tasks waiting for memory, % of time | 1 | 10 |
| memory available, % of RAM, at or below | 20 | 10 |
| CPU time the provider gave to other machines (steal), % | 5 | 15 |
| disk latency over the window, ms per operation, the disk having done 20 operations or more | 10 | 50 |
| a filesystem of 1 GB or more, % used | 80 | 90 |
| an OOM kill, less than ... hours ago | 24 | 1 |

The verdict is the worst finding: bad before warn; at the same level, a pressure (what slows the host now) before a symptom (latency, steal, memory available), before capacity and past events (space, OOM kills); then the furthest past its bad threshold. No finding: "nothing slows the host down", with the three pressures.

The disk finding names the disk where requests spent the most time: over the window when a disk was busy 10% of it or more, else since boot, the window being too quiet to say. It compares that disk's latency with the boot disk's; names its biggest user when it was busy 10% of the window or more, a container by bytes on that disk, and that container's busiest process when its traffic is mostly on that disk; says how long the agents (the container that mounts `/home/orca`) waited on a disk, and how many processes are stuck on one right now (state `D`).

The thresholds are `T` at the top of `doctor.py`, and the JSON carries them.

## Why it runs itself again

The agents run in `orca-host`, which sees its own processes only. The doctor needs the host's view, read-only, and `orca-host` must not have it for good. So `doctor`, run in a container, finds that container's image and runs itself again in a throwaway container of it (`docker run --rm`), which prints the report and is gone:

- `--pid host`, `--cgroupns host`: every process, and every container's cgroup.
- `SYS_PTRACE`: another user's `/proc/<pid>/io`, `cwd` and `root` (a postgres runs as 999, the agents as 1000).
- `SYSLOG`: the kernel log, where an OOM kill names its victim and its container.
- the Docker socket, read-only, and no network.

It takes nothing `orca-host` does not already hold: whoever reaches the Docker socket is root on the host. Without the socket, `doctor` reports what it can see and lists the rest under "Not measured".

Docker's AppArmor profile stays on. It refuses the host's own processes, which are unconfined: `/proc/1/root` among them, so a filesystem is measured through a path the doctor may stat. The Docker root is the container's own `/` (overlay reports its upper filesystem), the home is `/proc/<pid>/root/home/orca` of a process of the container that mounts it; a filesystem reachable neither way (`/boot/efi`, a data disk that no longer holds the home) is listed under its disk but not measured.

## What it cannot tell

- A process's I/O counters say how much, not on which disk; a thread that ends within the window takes its I/O with it, and a command that starts and ends within it is seen only in its container's.
- Writes the kernel makes on its own, the filesystem's journal first (`jbd2`), belong to no container. Many small synchronous writes (`fsync`) show up there: the doctor says how much of a disk's traffic comes from no container.
- Pressure is the host's, not a disk's: the disk is inferred from where requests spent their time.

## Beszel, for comparison

Beszel (0.21) already shows, per disk, latency, utilization and queue depth, and CPU iowait and steal; not pressure. Its extra filesystem is the data disk, shown as "home" (`/extra-filesystems/data__home`): an empty folder of that disk, so the agent sees its space and I/O and none of its content. Alerts and their channels (email over SMTP, Shoutrrr URLs) are set in its UI or through PocketBase's API, not by configuration, so the stack sets none. It has no custom link or widget.
