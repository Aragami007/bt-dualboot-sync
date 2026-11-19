# Dual-Boot Hardware Acceptance Guide & Execution Log (Issue #14)

This document provides the step-by-step execution procedure and recording template for the root disposable NTFS loop-mount gate (**Gate A**) and the real dual-boot hardware switching matrix (**Gate B**, Issue #14 AC1–AC4).

> [!IMPORTANT]
> Gate A (root disposable NTFS loop-mount verification on `ntfs3` and `ntfs-3g`) **passed** on `Katana-15-B13VFK` (2026-11-19). However, until all `[PENDING USER EXECUTION]` items in Gate B (Sections 1, 3, 4, 5, and 6) are completed and signed off on the target dual-boot machine, `bt-dualboot-sync` v4 claims validation **only** for the unprivileged synthetic suite (`193` tests), isolated target-laptop sandbox measurements recorded in [`docs/acceptance-report.md`](acceptance-report.md), and Gate A disposable NTFS loop-mount verification. Report any failure directly rather than weakening safety gates.

---

## 1. Recorded Environment & Timing Observations (AC3)

### Host Software & Driver Versions
Ubuntu host versions below were recorded directly on the target laptop (from [`docs/acceptance-report.md`](acceptance-report.md) and [`docs/windows-patch-feasibility.md`](windows-patch-feasibility.md)). Fill in the remaining Windows and device fields during hardware execution:

| Component | Observed / Recorded Version | Status |
| :--- | :--- | :--- |
| **Ubuntu OS** | `Ubuntu 26.04.1 LTS (x86_64)` | Recorded |
| **Linux Kernel** | `7.0.0-43-generic (#43-Ubuntu SMP PREEMPT_DYNAMIC)` | Recorded |
| **Kernel `ntfs3` Driver** | `/lib/modules/7.0.0-43-generic/kernel/fs/ntfs3/ntfs3.ko.zst` (`srcversion: 4D8C842ECCC7C756BFF9724`, POSIX ACLs enabled) | Recorded |
| **FUSE `ntfs-3g` Driver** | `ntfs-3g 2022.10.3 integrated FUSE 28` (package `1:2022.10.3-5ubuntu1.1`) | Recorded |
| **`ntfsprogs` (`mkntfs` / `ntfsinfo` / `ntfssecaudit`)** | `v2022.10.3 (libntfs-3g)` / `ntfssecaudit 1.5.0` | Recorded |
| **Python** | `Python 3.14.4` | Recorded |
| **BlueZ** | `BlueZ 5.85` (`5.85-4ubuntu0.4 amd64`) | Recorded |
| **systemd** | `systemd 259 (259.9-0ubuntu0.1)` | Recorded |
| **`reged` (`chntpw`)** | `reged version 0.1 140201` (`chntpw 140201-1.2build1`) | Recorded |
| **Windows Edition & Version (`winver`)** | `[PENDING USER EXECUTION]` (e.g., Windows 11 23H2 / 24H2) | `[PENDING USER EXECUTION]` |
| **Windows OS Build (`cmd /c ver`)** | `[PENDING USER EXECUTION]` (e.g., `10.0.xxxxx.xxxx`) | `[PENDING USER EXECUTION]` |
| **Shared Bluetooth Adapter Model** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **Test Device 1 (Classic BR/EDR Audio)** | `[PENDING USER EXECUTION]` (e.g., Noise 3 headphones) | `[PENDING USER EXECUTION]` |
| **Test Device 2 (CMF Buds)** | `CMF Buds` — `[PENDING USER EXECUTION: firmware/model notes]` | `[PENDING USER EXECUTION]` |

### Recorded Timing & Resource Observations
- **Synthetic test suite (`193` tests):** `3.242s` total wall time (unprivileged).
- **Idle watcher footprint (`bt-dualboot-sync --watch-pairing`, 3.0s window on target laptop):**
  - Threads: `1`
  - `VmRSS`: `36,220 kB` (`~35.4 MiB`), `VmSize`: `48,744 kB`
  - Idle CPU usage: `0.00%` (`utime=0`, `stime=0`, blocked in kernel `poll(-1)`)
  - Idle disk I/O delta: `0` bytes read/written (`rchar=0`, `wchar=0`, `syscr=0`, `syscw=0`)
- **Sandbox event-to-export latency (real kernel `inotify` -> `1.5s` settle -> `--pairing-trigger` -> `reged -N` rehearsal -> backup -> `write_intent` -> 16-byte in-place patch -> `reged -x` verify):** `1.505s` (`0` BlueZ restarts).
- **Live dual-boot `--boot` run wall time (`systemd` journal):** `[PENDING USER EXECUTION]`
- **Live dual-boot `--shutdown` run wall time (`systemd` journal):** `[PENDING USER EXECUTION]`
- **Live dual-boot `--pairing-trigger` event-to-export wall time on real NTFS:** `[PENDING USER EXECUTION]`

---

## 2. Pre-Flight Gates: Disposable NTFS & Interruption Verification (AC4)

> [!CAUTION]
> **Never intentionally power-cut, force-reset, or unplug the user's live Windows disk to test interrupted writes.** All unsafe interruption, torn-write, and loop-mount exercises MUST be run on disposable synthetic fixtures first. In-place registry byte patching is not power-loss atomic; if power fails mid-write on a live disk and Windows boots before Ubuntu recovery runs, Windows may observe an incomplete key.

### Step 2.1: Run Disposable Unsafe-Interruption & Synthetic Suite
Before touching root or the live Windows partition, verify that all synthetic interruption and recovery tests pass:

```bash
python3 -W ignore::ResourceWarning -m unittest tests.test_interrupted_recovery tests.test_integrated_handoff -v
python3 scripts/verify_ntfs_patch.py --self-test
```

What this verifies on disposable fixtures:
- Interruption before backup, after backup (before `write_intent`), after `write_intent` (all-old bytes on disk), mid-write (old/new byte mixture), after byte write (all-new bytes before state commit), and after state commit.
- Refusal (`needs_attention`, zero writes, zero whole-hive restoration) when Windows boots in between (`seq1`/`seq2` or `untouched_sha256` changed), when structural offsets shift, when a third unrelated key appears, when unknown payload bytes exist, or when current Ubuntu source keys no longer authorize the planned target bytes.

- **Pre-flight 2.1 Status:** **PASS** (verified in synthetic suite; `193` total tests passing).

### Step 2.2: Gate A — Root Disposable NTFS Loop-Mount Verification
Run the disposable loop-mount verification script as root on the target Ubuntu machine for both Linux NTFS drivers:

```bash
sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3
sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g
```

What each run does on a disposable 32 MiB sparse NTFS image (`tempfile.TemporaryDirectory()`, default `--image-size-mb 32`; `--self-test` uses 16 MiB):
1. Formats an NTFS volume (`mkfs.ntfs`), loop-mounts it with the requested driver (`ntfs3` or `ntfs-3g`), and creates a synthetic `SYSTEM` hive (`0o640`).
2. Captures pre-patch inode, mode/uid/gid, extended attributes (`os.listxattr` / `os.getxattr`), NTFS security descriptor audit (`ntfssecaudit -v`), `untouched_sha256`, and full `reged -x` export.
3. Rehearses (`win_patch.rehearse_patch`) and applies (`win_patch.apply_in_place_patch`) a 16-byte in-place patch with `O_RDWR` + `lseek` + `write` + `fsync`.
4. Unmounts, verifies clean volume state (`ntfsinfo -m`), remounts, and asserts that inode, mode/uid/gid, xattrs, NTFS security descriptor, `untouched_sha256`, and all unrelated registry keys are unchanged while targeted keys read back the updated bytes.

| Driver | Command | Exit Code | Security Descriptor / Inode / `untouched_sha256` Unchanged? | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **`ntfs3` (kernel)** | `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3` | `0` (**PASS**) | Yes (`inode=30 (mft=30)`, `mode=0o100640`, `size=12288`, `xattrs=['$LXGID', '$LXMOD', '$LXUID']`, `changed_bytes=32`, `untouched_sha256=7bfe02d608457cdb...`) | Verified on `Katana-15-B13VFK` (2026-11-19): `PASS [ntfs-loop driver=ntfs3] inode=30 (mft=30), mode=0o100640, size=12288, xattrs=['$LXGID', '$LXMOD', '$LXUID'], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...` |
| **`ntfs-3g` (FUSE)** | `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g` | `0` (**PASS**) | Yes (`inode=67 (mft=67)`, `mode=0o100640`, `size=12288`, `xattrs=[]`, `changed_bytes=32`, `untouched_sha256=7bfe02d608457cdb...`) | Verified on `Katana-15-B13VFK` (2026-11-19): `PASS [ntfs-loop driver=ntfs-3g] inode=67 (mft=67), mode=0o100640, size=12288, xattrs=[], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...` |

> [!WARNING]
> **Gate A Fallback Rule:** If either driver fails `verify_ntfs_patch.py` (unexpected security-descriptor change, inode replacement, or corrupted read-back), do **not** enable Windows writes with that driver. Lock the installation to pull-only mode (`sudo bt-dualboot-sync --set-pull-only`) and record the failure above.

---

## 3. Device Inventory & CMF Buds Transport / Key Inspection (AC2)

Hardware validation must cover at least **two distinct Bluetooth audio devices**, including **CMF Buds**, and inspect which transport and key types CMF Buds use in Windows and Ubuntu without claiming BLE synchronization support.

### Inspection Commands (Redacted — Never Log Raw Keys)

1. **Inspect Ubuntu BlueZ record sections (prints section names only, never raw keys):**
   ```bash
   sudo grep -H -E '^\[(General|LinkKey|LongTermKey|IdentityResolvingKey|SlaveLongTermKey|PeripheralLongTermKey|LocalSignatureKey|RemoteSignatureKey)\]' /var/lib/bluetooth/*/*/info
   ```
2. **Inspect Ubuntu device name and transport bearers via BlueZ:**
   ```bash
   bluetoothctl devices
   # For each device MAC:
   bluetoothctl info <DEVICE_MAC> | grep -E '(Name:|Paired:|Bonded:|UUID: Audio|Bearer)'
   ```
3. **Inspect `bt-dualboot-sync --status` classification (redacted `sha256:...` fingerprints):**
   ```bash
   sudo bt-dualboot-sync --status
   ```
   - `in_sync` / `export_pending` / `needs_attention` (without `partially_supported`): Classic BR/EDR `[LinkKey]` only.
   - `partially_supported`: Classic BR/EDR `[LinkKey]` is present alongside one or more BLE key sections (`[LongTermKey]`, `[IdentityResolvingKey]`, etc.). Classic `[LinkKey]` synchronization runs, while BLE credentials remain untouched and unsynchronized.
   - `unsupported`: BLE-only record with no classic `[LinkKey]`.

### Recorded Device & CMF Buds Key Inspection Table

| Device | Ubuntu `/var/lib/bluetooth/<adapter>/<device>/info` Sections | Windows `BTHPORT\Parameters\Keys\<adapter>` Entry Type | `bt-dualboot-sync --status` Classification | Classic Audio (`A2DP` / `HFP`) Works After Sync? | Notes (No BLE Sync Claimed) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Device 1** (`[PENDING USER EXECUTION: e.g. Noise 3]`) | `[PENDING USER EXECUTION: e.g. [General], [LinkKey]]` | `[PENDING USER EXECUTION: 16-byte REG_BINARY value]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **Device 2 (`CMF Buds`)** | `[PENDING USER EXECUTION: record whether [LinkKey] only or [LinkKey] + [LongTermKey]/[IdentityResolvingKey]]` | `[PENDING USER EXECUTION: record 16-byte REG_BINARY value and whether BLE subkey exists]` | `[PENDING USER EXECUTION: in_sync or partially_supported]` | `[PENDING USER EXECUTION]` | BLE keys (if present) are **not** synced; classic BR/EDR `[LinkKey]` only. |

---

## 4. Ten Full `Windows -> Ubuntu -> Windows` Cycles Without Re-Pairing (AC1)

### Procedure
1. Complete initial setup (`sudo ./install.sh`), ensure Windows Fast Startup and hibernation (`hiberfil.sys`) are disabled, and verify `sudo bt-dualboot-sync --status` reports all tested devices `in_sync` and all 6 Windows safety gates `ok`.
2. For each of the **10 cycles**:
   - **Start in Windows:** Confirm test devices connect without re-pairing and play audio cleanly. Shut down Windows completely.
   - **Boot into Ubuntu:** Run `sudo bt-dualboot-sync --status`. Confirm test devices connect without re-pairing and play audio cleanly.
   - **Shut down Ubuntu and boot back into Windows:** Confirm test devices connect in Windows without re-pairing and play audio cleanly.

### 10-Cycle Execution Log

| Cycle | Windows Start (Connect + Audio OK?) | Ubuntu Boot (`--status` + Connect + Audio OK?) | Windows Return (Connect + Audio OK?) | Re-Pairing Required? (Must be `No`) | Notes / Timestamps |
| :---: | :--- | :--- | :--- | :---: | :--- |
| **1** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **2** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **3** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **4** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **5** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **6** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **7** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **8** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **9** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **10** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |

---

## 5. Re-Pair Once in Each OS & Validate Next Switch (AC2)

### Test R1: Re-Pair in Windows -> Validate Switch to Ubuntu
1. Boot into **Windows**.
2. Remove/forget and re-pair the test device(s) in Windows Bluetooth settings, or trigger an in-place re-pair. Confirm audio playback works in Windows.
3. Shut down Windows completely (Fast Startup off) and boot into **Ubuntu**.
4. In Ubuntu, inspect the boot sync result:
   ```bash
   sudo bt-dualboot-sync --status
   journalctl -u bt-dualboot-sync.service -b
   ```
5. Expected behavior:
   - `bt-dualboot-sync --boot` ran before `bluetooth.service` started, detected that the Ubuntu key still matched the saved baseline while the Windows key changed, and pulled the new key into `/var/lib/bluetooth/<adapter>/<device>/info`.
   - `sudo bt-dualboot-sync --status` shows `in_sync` (or `partially_supported` with matching classic key fingerprint).
   - The device connects and plays audio in Ubuntu **without re-pairing in Ubuntu**.

| Device | Re-Paired in Windows? | Ubuntu `--boot` Pull Succeeded? | Ubuntu `--status` Fingerprints Match? | Ubuntu Connect & Audio Playback Without Re-Pair? | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Device 1** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **Device 2 (`CMF Buds`)** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |

### Test R2: Re-Pair in Ubuntu -> Validate Immediate Export & Switch to Windows
1. While in **Ubuntu**, place the test device in pairing mode and re-pair it in Ubuntu (or remove and re-pair it, noting that removing and re-pairing in Ubuntu keeps the same `<adapter>/<device>` MAC directory). Confirm audio playback works in Ubuntu.
2. Within ~5–10 seconds of pairing completion (before rebooting), check the pairing watcher and status:
   ```bash
   sudo bt-dualboot-sync --status
   journalctl -u bt-dualboot-sync-trigger.service -u bt-dualboot-sync.service -b
   ```
3. Expected behavior in Ubuntu:
   - `bt-dualboot-sync-trigger.service` (`--watch-pairing`) detected the settled write to `/var/lib/bluetooth/<adapter>/<device>/info` after ~1.5s and ran `bt-dualboot-sync --pairing-trigger` without restarting `bluetooth.service` or dropping the active audio connection.
   - `win_patch.py` rehearsed the 16-byte edit on a copy, created a private backup in `/var/lib/bt-dualboot-sync/backups/SYSTEM-*`, recorded `write_intent`, patched the Windows `SYSTEM` hive in place, verified `reged -x` read-back, and updated the baseline.
   - `sudo bt-dualboot-sync --status` already reports `in_sync` before Ubuntu shuts down.
4. Reboot from Ubuntu into **Windows**.
5. Expected behavior in Windows:
   - Windows boots cleanly with zero registry or filesystem warnings.
   - The device connects and plays audio in Windows **without re-pairing in Windows**.

| Device | Re-Paired in Ubuntu? | Immediate `--pairing-trigger` Export Succeeded (<10s, No BT Drop)? | Windows Booted Cleanly? | Windows Connect & Audio Playback Without Re-Pair? | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Device 1** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |
| **Device 2 (`CMF Buds`)** | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` | `[PENDING USER EXECUTION]` |

---

## 6. Final Hardware Sign-Off Checklist (AC5 & AC6)

Only mark hardware validation complete when every item below is checked on the target machine:

- [x] Gate A passed (`sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3` and `--driver ntfs-3g` both exited `0` with unchanged NTFS security descriptors and file identity — verified on `Katana-15-B13VFK`, 2026-11-19).
- [ ] All 10 `Windows -> Ubuntu -> Windows` cycles completed without re-pairing and with verified audio playback after every switch.
- [ ] Re-pair in Windows -> switch to Ubuntu verified with audio playback for at least 2 devices.
- [ ] Re-pair in Ubuntu -> immediate pairing-trigger export -> switch to Windows verified with audio playback for at least 2 devices.
- [ ] CMF Buds transport and key sections inspected and recorded without claiming BLE credential synchronization.
- [ ] Exact Windows version/build and live boot/shutdown/trigger timings recorded in Section 1.
- [ ] Limits around hibernation (`hiberfil.sys`), Fast Startup, BitLocker, incomplete dual-mode (BLE) support, and Windows booting before Ubuntu recovery remain explicitly documented in [`README.md`](../README.md).
