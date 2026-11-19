# Pairing Trigger Spike & Measurements (Issue #11)

## 1. Goal & Target Environment

Determine the minimal, reliable mechanism on Ubuntu (`BlueZ 5.85`, `systemd 259`, `Python 3.14.4`) to detect completed new or repeated classic BR/EDR Bluetooth pairings (including **in-place re-pairing of an already-paired device**), wait for settled records, coalesce bursts, and invoke one-shot synchronization (`bt-dualboot-sync --pairing-trigger`) while sleeping with zero recurring disk scans when idle.

### Observed Host Versions
- **BlueZ:** `BlueZ 5.85` (`bluetoothctl: 5.85`, `bluetoothd -v: 5.85`, package `bluez 5.85-4ubuntu0.4 amd64`)
- **systemd:** `systemd 259` (`259.9-0ubuntu0.1`)
- **Python:** `Python 3.14.4`
- **Bluetooth pairing directory:** `/var/lib/bluetooth` (`drwx------ root:root`), storing device records at `/var/lib/bluetooth/<adapter>/<device>/info`.

---

## 2. Evidence-Based Comparison of Candidate Mechanisms

### A. BlueZ 5.85 D-Bus Signals (`org.bluez`)
Inspected the live `org.bluez` tree via `busctl tree org.bluez` and `busctl introspect org.bluez /org/bluez/hci0/dev_XX_XX_XX_XX_XX_XX`:
- `/` implements `org.freedesktop.DBus.ObjectManager` (`GetManagedObjects`, `InterfacesAdded`, `InterfacesRemoved`).
- `/org/bluez/hci0` implements `org.bluez.Adapter1` and `org.freedesktop.DBus.Properties`.
- `/org/bluez/hci0/dev_XX_XX_XX_XX_XX_XX` implements `org.bluez.Device1`, `org.freedesktop.DBus.Properties` (`PropertiesChanged`), `org.bluez.Bearer.BREDR1`, and `org.bluez.MediaControl1`.
- Relevant properties on `org.bluez.Device1`: `Adapter`, `Address`, `Paired` (`b`, `emits-change`), `Bonded` (`b`, `emits-change`), `Connected` (`b`, `emits-change`), `ServicesResolved` (`b`, `emits-change`).
- Signals on `org.bluez.Device1`: only `Disconnected (ss)`. There is **no** `LinkKey` property and **no** `LinkKeyChanged` signal on D-Bus.
- **New pairing:** Emits `ObjectManager.InterfacesAdded` and/or `PropertiesChanged` on `org.bluez.Device1` with `Paired=true` / `Bonded=true`.
- **In-place re-pairing of an existing paired device:**
  - When a device is already paired (`Paired=true`, `Bonded=true`) and is re-paired in place without first removing the device record, `Paired` and `Bonded` remain `true`.
  - D-Bus `PropertiesChanged` only fires on value transitions; `true -> true` emits **no `Paired` or `Bonded` `PropertiesChanged` signal**.
  - Furthermore, BlueZ emits D-Bus property changes asynchronously relative to flushing `/var/lib/bluetooth/<adapter>/<device>/info` to disk, so reading `info` immediately upon a D-Bus signal can observe the pre-flush file.
  - Using `python3-dbus` (`1.4.0`) + `python3-gi` (`GLib` main loop) adds external runtime dependencies (`26,456 kB` standalone D-Bus loop baseline RSS before loading `bt-dualboot-sync`) and requires D-Bus bus-owner tracking (`NameOwnerChanged`) plus disk-polling workarounds on every `Connected=true` transition.

### B. `systemd 259` `.path` Unit (`PathChanged=` / `PathModified=`)
Inspected `man systemd.path` on `systemd 259`:
- **No glob support on `PathChanged=` / `PathModified=`:** Only `PathExistsGlob=` supports globs (which triggers continuously whenever any matching file exists, rather than on modifications). `PathChanged=` and `PathModified=` pass literal paths to `inotify_add_watch()`; `/var/lib/bluetooth/*/*/info` is treated as a literal path containing `*` and **never fires**.
- **Non-recursive `inotify`:** Watching `/var/lib/bluetooth` with `PathChanged=` or `PathModified=` only watches direct children of `/var/lib/bluetooth` (adapter directories), not writes or atomic renames to `<adapter>/<device>/info` two levels deeper.
- **Verdict:** `systemd.path` cannot detect new pairings or in-place re-pairings of `/var/lib/bluetooth/<adapter>/<device>/info`.

### C. Stdlib 2-Level Linux `inotify` Watcher (`bt-dualboot-sync --watch-pairing`)
Uses Linux kernel `inotify` directly via Python stdlib `ctypes` (`inotify_init1(IN_NONBLOCK | IN_CLOEXEC)`, `inotify_add_watch`, `inotify_rm_watch`) and `select.poll()`:
- Watches `/var/lib/bluetooth` (plus its nearest existing ancestor directory so `/var/lib/bluetooth` creation/recreation is caught), each `<adapter>` directory, and each `<adapter>/<device>` directory for `IN_CREATE | IN_MOVED_TO | IN_CLOSE_WRITE | IN_MODIFY | IN_ATTRIB | IN_DELETE | IN_DELETE_SELF | IN_MOVED_FROM | IN_MOVE_SELF | IN_DONT_FOLLOW`.
- **Does not watch** `IN_OPEN`, `IN_ACCESS`, or `IN_CLOSE_NOWRITE`, so read-only scans of `info` by `bt-dualboot-sync` generate zero `inotify` events.
- **New pairing:** Detects `<adapter>/<device>` directory creation (`IN_CREATE`), attaches a watch immediately, and schedules a settle window (`1.5s` default) to catch `info` creation even if `info` was written before the new directory watch attached.
- **In-place re-pairing of an existing device:** Directly observes `IN_MOVED_TO` (atomic temp file replacement) and `IN_CLOSE_WRITE` / `IN_MODIFY` on `<adapter>/<device>/info`, which BlueZ always performs when persisting an updated `[LinkKey]`.
- **Sleeping when idle:** When no settle timer is active, `select.poll().poll(None)` blocks indefinitely in the kernel (`timeout = -1`) with zero periodic polling and zero disk scans.

### Summary Comparison

| Criterion | BlueZ 5.85 D-Bus (`Paired`/`Bonded`) | `systemd 259` `.path` (`PathChanged=`) | Stdlib 2-Level `inotify` (`--watch-pairing`) |
| :--- | :--- | :--- | :--- |
| **New device pairing** | Works (`InterfacesAdded` / `Paired -> true`) | **Fails** (no globs; non-recursive) | **Works** (watches `bt_dir`, `<adapter>`, `<device>`) |
| **In-place re-pairing of existing device** | **Misses** (`Paired`/`Bonded` stay `true -> true`) | **Fails** (cannot watch `*/*/info`) | **Works** (`IN_MOVED_TO` / `IN_CLOSE_WRITE` on `info`) |
| **Settle & burst coalescing** | Requires custom timer after D-Bus signal | Limited by systemd unit rate limits | Built-in sliding `1.5s` settle timer (capped at `10s`) |
| **Partial / multi-step record writes** | Race-prone against async disk flush | Race-prone (fires before write completes) | Defers trigger until `[LinkKey]` is complete and settled |
| **BlueZ restart / adapter hotplug / resume** | Requires `NameOwnerChanged` + `GetManagedObjects` | N/A | Kernel watches survive BlueZ restarts; auto-watches new adapters; handles `SIGHUP`/`SIGUSR1` + initial reconciliation |
| **Self-generated import loop suppression** | Must filter D-Bus reload signals | N/A | Compares `linux_keys()` against tracked map + `state.json` `baseline` / `expected_ubuntu_key` |
| **External dependencies** | `python3-dbus`, `python3-gi` (`GLib`) | None (broken for 2-level path) | **None** (Python 3 stdlib `ctypes` + `select`) |

### Chosen Mechanism
**Stdlib 2-level Linux `inotify` watcher (`bt-dualboot-sync --watch-pairing`)** paired with `bt-dualboot-sync-trigger.service` (`After=local-fs.target bt-dualboot-sync.service bluetooth.service`, `PartOf=bluetooth.service`) invoking `bt-dualboot-sync --pairing-trigger` (which implies `--no-restart` and a 10-second default attempt budget).

---

## 3. Host Measurements: Idle CPU, VmRSS, Disk I/O, and Event-to-Export Latency

Measured on the target Ubuntu host (`Python 3.14.4`, `BlueZ 5.85`, `systemd 259`) by running `bt-dualboot-sync --watch-pairing --bt-dir <tmp_bt> --state-dir <tmp_state>` and inspecting `/proc/<pid>/status`, `/proc/<pid>/stat`, `/proc/<pid>/io`, and `ps`:

### Idle Resource Footprint & Zero Recurring Idle Disk Scans
- **Threads:** `1`
- **`VmRSS`:** **`34,636 kB` (`~33.8 MiB`)** (`VmSize: 47,200 kB`, `VmPeak: 47,200 kB`)
- **Idle CPU usage (3.0-second idle observation window after startup):**
  - `/proc/<pid>/stat` user CPU ticks delta (`utime`): **`0` ticks**
  - `/proc/<pid>/stat` kernel CPU ticks delta (`stime`): **`0` ticks**
  - Measured idle CPU%: **`0.0%`** (process parked in kernel `poll(-1)` with `timeout=None`, `voluntary_ctxt_switches: 1`).
- **Verification of zero recurring idle disk scans (`/proc/<pid>/io` before vs. after 3.0s idle window):**
  - Before 3.0s idle sleep: `rchar: 2224359`, `wchar: 0`, `syscr: 235`, `syscw: 0`, `read_bytes: 0`, `write_bytes: 0`
  - After 3.0s idle sleep: `rchar: 2224359`, `wchar: 0`, `syscr: 235`, `syscw: 0`, `read_bytes: 0`, `write_bytes: 0`
  - Idle delta: **`rchar_delta = 0`, `syscr_delta = 0`, `syscw_delta = 0`, `read_bytes_delta = 0`, `write_bytes_delta = 0`**.

### Event-to-Export Latency
- **End-to-end event-to-export latency** (real Linux kernel `inotify` event on `<adapter>/<device>/info` -> default `1.5s` settle window -> `run_sync` with `--pairing-trigger` -> `reged -N` rehearsal -> verified backup -> `write_intent` -> in-place 16-byte Windows SYSTEM hive patch -> `reged -x` read-back verification):
  - Measured latency: **`1.513s`** (well under the ~10-second requirement).
