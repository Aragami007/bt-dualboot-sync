# Windows In-Place Hive Patch Feasibility Record (Issue #7)

This document records the local tooling/driver versions, synthetic hive rehearsal measurements, and remaining root/hardware gates for in-place `SYSTEM` hive patching (`win_patch.py` and `scripts/verify_ntfs_patch.py`).

## Live Writer Status

- **In-place Windows writer in `bt-dualboot-sync`:** **wired via `win_patch.py` and gated on Ticket #5 safety checks** (`installation_identity`, `mount_safety`, `hive_clean`, `control_set`, `fast_startup_disabled`, `hiberfil_absent`).
- Before modifying a live hive, `push_to_windows` rehearses on a copy (`win_patch.rehearse_patch`), revalidates source keys, safety policy, and live hive identity, creates a private (`0o700`/`0o600`) verified backup, persists a durable `write_intent`, applies only changed bytes in place (`win_patch.apply_in_place_patch`), verifies full `reged -x` read-back and clean header, and durably commits baseline/intent state.
- **Non-atomic power-loss & Windows-boot-before-recovery limitation:** In-place byte patching is **not atomic under power loss**. If power fails mid-write and **Windows boots before Ubuntu can run recovery**, Windows may observe an incomplete key. On a later Ubuntu run, `recover_write_intent` revalidates Ticket #5 safety gates, `installation_id`, hive identity, structural offsets, `untouched_sha256`, and source authorization before repairing a recorded old/new byte mixture, refuses recovery (`needs_attention`, no write) on unknown bytes or intervening Windows changes, and **never** automatically restores whole-hive backups.
- Root disposable NTFS loop-mount verification (Gate A: `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3` and `ntfs-3g`) **passed** on `Katana-15-B13VFK` (2026-11-19); real hardware dual-boot acceptance (Gate B, #14) remains **PENDING USER EXECUTION** on the target hardware host.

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
   - Verified `mkfs.ntfs -F -q` image creation, `ntfsinfo -m` clean volume check, `ntfscp` hive copy-in, and `ntfsinfo -t -F /SYSTEM` MFT/security metadata parsing on a 16 MiB sparse image file (`ntfssecaudit` requires root/loop-mount mode).
   - Verified `win_patch.apply_in_place_patch` (`O_RDWR` + `lseek` + `write` + `fsync` + read-back) on a local synthetic hive with `0o640` permissions and unrelated registry keys: inode, mode, size, `untouched_sha256`, and unrelated registry contents remained unchanged while targeted keys read back the new values via `reged -x`.
   - Verified `scripts/verify_ntfs_patch.py` fails closed with exit code `1` when invoked in real loop-mount mode without root privileges.

## Root & Hardware Gates

- **Gate A — Root disposable NTFS loop-mount verification: PASS (`Katana-15-B13VFK`, 2026-11-19):**
  - Executed as root on the target host for both Linux NTFS drivers:
    - `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3`:
      `PASS [ntfs-loop driver=ntfs3] inode=30 (mft=30), mode=0o100640, size=12288, xattrs=['$LXGID', '$LXMOD', '$LXUID'], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...`
    - `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g`:
      `PASS [ntfs-loop driver=ntfs-3g] inode=67 (mft=67), mode=0o100640, size=12288, xattrs=[], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...`
  - This exercised `mount -o loop` -> place synthetic hive with `0o640` / NTFS security descriptor -> `stat` + `os.listxattr`/`os.getxattr` + `ntfssecaudit -v` + full `reged -x` -> in-place patch (`O_RDWR` + `lseek` + `write` + `fsync`) -> `umount` + `ntfsinfo -m` clean check -> remount -> verified unchanged inode, mode/uid/gid/xattrs/security descriptor, unrelated registry values, `untouched_sha256`, and `reged -x` read-back.
- **Gate B — Hardware dual-boot acceptance (parent #2 / #14): PENDING USER EXECUTION:** real `Windows -> Ubuntu -> Windows` switching cycles (10+ cycles, re-pair in each OS, CMF Buds check, audio playback) remain pending user execution.
