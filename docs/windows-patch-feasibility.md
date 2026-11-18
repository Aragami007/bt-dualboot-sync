# Windows In-Place Hive Patch Feasibility Record (Issue #7)

This document records the local tooling/driver versions, synthetic hive rehearsal measurements, and remaining root/hardware gates for in-place `SYSTEM` hive patching (`win_patch.py` and `scripts/verify_ntfs_patch.py`).

## Live Writer Status

- **New in-place Windows writer in `bt-dualboot-sync`:** **disabled** (not wired or enabled in `bt-dualboot-sync`).
- Enabling live in-place Windows writes remains gated on passing the root disposable NTFS loop-mount exercise below and completing ticket #8 (durable intent + conservative recovery + safety gates).
- In-place byte patching is **not atomic under power loss**: if power fails mid-write and Windows boots before Ubuntu can run recovery, Windows may observe an incomplete key.

## Measured Local Tooling and Driver Versions

Observed on the verification host:

- **OS:** Ubuntu 26.04.1 LTS (`x86_64`)
- **Kernel:** `7.0.0-43-generic` (`#43-Ubuntu SMP PREEMPT_DYNAMIC`)
- **Python:** `3.14.4`
- **`reged` (`chntpw`):** `reged version 0.1 140201` (package `chntpw 140201-1.2build1`)
- **`mkfs.ntfs` / `mkntfs`:** `mkntfs v2022.10.3 (libntfs-3g)`
- **`ntfs-3g`:** `ntfs-3g 2022.10.3 integrated FUSE 28` (package `ntfs-3g 1:2022.10.3-5ubuntu1.1`)
- **`ntfsinfo`:** `ntfsinfo v2022.10.3 (libntfs-3g)`
- **`ntfssecaudit`:** `ntfssecaudit 1.5.0`
- **Kernel `ntfs3` module:** `/lib/modules/7.0.0-43-generic/kernel/fs/ntfs3/ntfs3.ko.zst` (`vermagic: 7.0.0-43-generic SMP preempt mod_unload modversions`, `srcversion: 4D8C842ECCC7C756BFF9724`, `Enabled Linux POSIX ACLs support`)

## What Was Measured (Unprivileged Synthetic Suite & Self-Test)

All unprivileged checks below ran against synthetic `regf` hives built by `tests/hive_builder.py` (zero personal hives or keys):

1. **Structural `regf` mapping (`win_patch.map_hive_targets`):**
   - Verified exact `vk_offset` and `payload_offset` resolution in the active `Select\Current` ControlSet across single- and multi-ControlSet, multi-adapter, multi-device, and BLE-mixed synthetic hives.
   - Verified fail-closed rejection (`win_patch.PatchError`) on: truncated/short hives, bad `regf` magic, header checksum mismatch, mismatched `seq1`/`seq2` (dirty hive), non-`hbin` / compressed layouts, `hbins_size` EOF mismatch, missing `Select` or active `ControlSet`, missing adapter/device values, wrong value type (`REG_SZ`), inline (`<=4`-byte) values, non-16-byte values, `>16344`-byte (`big-data`) values, unallocated or truncated data cells, and aliased data cells across targets.
2. **Copied-hive `reged -I -C -N` rehearsal (`win_patch.rehearse_patch`):**
   - Reproduced exact targeted-byte behavior on synthetic hives: identical file size, 4096-byte `regf` header untouched, sequence numbers unchanged, all changed bytes strictly inside the verified 16-byte payload ranges (allowing unchanged bytes inside a targeted payload to remain equal, e.g. 24 changed bytes across two 16-byte edits when 8 bytes matched), and full `reged -x` exports differing **only** in the targeted `Keys\<adapter>\<device>` values in the active ControlSet.
   - Verified fail-closed rejection on simulated length changes, header edits, out-of-range byte edits, non-matching target payloads, malformed/empty/truncated `.reg` exports, and extra/unrelated export diffs.
3. **Unprivileged disposable NTFS image & local in-place patch (`python3 scripts/verify_ntfs_patch.py --self-test`):**
   - Verified `mkfs.ntfs -F -q` image creation, `ntfsinfo -m` clean volume check, and `ntfssecaudit -a` volume audit on a 16 MiB sparse image file.
   - Verified `win_patch.apply_in_place_patch` (`O_RDWR` + `lseek` + `write` + `fsync` + read-back) on a local synthetic hive with `0o640` permissions and unrelated registry keys: inode, mode, size, `untouched_sha256`, and unrelated registry contents remained unchanged while targeted keys read back the new values via `reged -x`.
   - Verified `scripts/verify_ntfs_patch.py` fails closed with exit code `1` when invoked in real loop-mount mode without root privileges.

## Pending Gate Requiring Root / Hardware Environment

- **Root disposable NTFS loop-mount verification (not yet executed on this host because passwordless `sudo` / root is unavailable in this environment):**
  - Run as root before enabling live Windows writes in ticket #8:
    ```bash
    sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3
    sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g
    ```
  - This exercises `mount -o loop` -> place synthetic hive with `0o640` / NTFS security descriptor -> `stat` + `os.listxattr`/`os.getxattr` + `ntfssecaudit -v` + full `reged -x` -> in-place patch (`O_RDWR` + `lseek` + `write` + `fsync`) -> `umount` + `ntfsinfo -m` clean check -> remount -> verify unchanged inode, mode/uid/gid/xattrs/security descriptor, unrelated registry values, `untouched_sha256`, and `reged -x` read-back (allowing normal filesystem timestamps to update).
- **Hardware dual-boot acceptance (parent #2 / ticket #8):** real Windows -> Ubuntu -> Windows switching tests remain pending until after ticket #8.
