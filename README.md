# bt-dualboot-sync

Keep classic Bluetooth pairings synchronized between Windows and Ubuntu on a dual-boot computer.

The goal is seamless switching between operating systems without repeatedly pairing headphones, earbuds, or speakers. Both operating systems share the same physical Bluetooth adapter, so a classic Bluetooth device stores one link key for that adapter address. Pairing again in one OS leaves the other OS with an obsolete link key (`br-connection-key-missing`).

## Project status

**Current version: v4 (`STATE_VERSION = 4`), feature-complete on the synthetic test suite with Gate A (root disposable NTFS loop-mount verification) passed; Gate B (real dual-boot hardware acceptance, #14) remains pending user execution.**

- **Validated in synthetic CI and target-laptop sandbox (`193` tests):** The session-aware synchronization engine, v4 state schema and v2 migration, explicit `--probe`/`--choose` conflict resolution, 6-gate Windows safety policy, `win_patch.py` in-place registry byte patching and conservative `write_intent` recovery, BlueZ-coordinated Ubuntu updates, sleeping 2-level `inotify` pairing watcher (`--watch-pairing`), and bounded pending-only retry scheduler (`--retry-pending`) are implemented and verified against disposable synthetic `SYSTEM` hives and temporary sandboxes (see [`docs/acceptance-report.md`](docs/acceptance-report.md), [`docs/windows-patch-feasibility.md`](docs/windows-patch-feasibility.md), and [`docs/pairing-trigger-spike.md`](docs/pairing-trigger-spike.md)).
- **Gate A — Root disposable NTFS loop-mount verification (PASS on `Katana-15-B13VFK`, 2026-11-19):** Both `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3` and `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g` exited `0` with unchanged inode, mode `0o100640`, size `12288`, `changed_bytes=32`, `untouched_sha256=7bfe02d608457cdb...`, and NTFS security descriptors (see [`docs/hardware-acceptance.md`](docs/hardware-acceptance.md)).
- **Gate B — Real dual-boot hardware switching matrix (#14, PENDING USER EXECUTION):** Passing unprivileged synthetic tests, sandbox latency/resource measurements, and Gate A disposable NTFS loop-mount checks is **not** proof of real dual-boot hardware compatibility. Manual hardware acceptance (10+ full `Windows -> Ubuntu -> Windows` cycles without re-pairing, 1 re-pair in each OS followed by a verified switch, CMF Buds key/transport inspection, and audio playback verification) remains **PENDING USER EXECUTION** before claiming validated hardware support (see [`docs/hardware-acceptance.md`](docs/hardware-acceptance.md)).
- **Validation policy:** Support is claimed **only** for tested configurations. If any NTFS driver or hardware check fails, report the failure and keep Windows writes disabled (`sudo bt-dualboot-sync --set-pull-only`) rather than weakening safety gates.

## What works today

- **Reads classic BR/EDR link keys** from the Windows `SYSTEM` registry hive (`Select\Current` -> `ControlSet00N\Services\BTHPORT\Parameters\Keys\<adapter>\<device>`) and Ubuntu BlueZ records (`/var/lib/bluetooth/<adapter>/<device>/info` under `[LinkKey]`).
- **Session-aware reconciliation:** Combines a versioned trusted baseline, persisted Windows installation identity, pre-reconciliation boot observations, current-boot Ubuntu snapshot, kernel boot ID, and durable pending operation preconditions (`direction`, `source_fingerprint`, `target_fingerprint`) in `/var/lib/bt-dualboot-sync/state.json`. Never uses file modification timestamps or a blind Windows tie-breaker.
- **Preserves pending exports across Ubuntu reboots:** A failed Ubuntu-to-Windows export remains a pending push across direct Ubuntu-to-Ubuntu reboots and subsequent shutdowns, never reversing into a pull of the older Windows key.
- **Safe Ubuntu updates:** Updates only `[LinkKey] -> Key` in existing BlueZ `info` files via private same-directory temp file + `fsync` + atomic rename + directory `fsync` while BlueZ is stopped, preserving `Type`, `PINLength`, and all other fields. Manual pulls stop BlueZ only when a key actually changes and restore Bluetooth's prior running and powered state afterward.
- **Safe in-place Windows hive patching (`win_patch.py`):** Rehearses existing-value 16-byte edits on a private copy using `reged -N`, verifies identical file length, untouched 4 KiB `regf` header and sequence numbers, byte changes strictly within verified 16-byte target payloads, and exact `reged -x` export equivalence, stores a private backup (`0o700`/`0o600`), records a durable `write_intent`, patches only the changed key bytes in place (`O_RDWR` + `fsync`), and verifies read-back—only when all 6 Windows safety gates pass.
- **Immediate Ubuntu pairing trigger & bounded retries:** Runs at boot (`--boot`, before BlueZ), at shutdown (`--shutdown`, after BlueZ), immediately after Ubuntu pairings via a sleeping `inotify` daemon (`bt-dualboot-sync-trigger.service` running `--watch-pairing` -> `--pairing-trigger`), and via pending-only one-shot timers (`bt-dualboot-sync-retry` running `--retry-pending` with `5s -> 30s -> 2m -> 10m + jitter` backoff).
- **Single-instance locking:** Serializes all manual and automatic runs via `/var/lib/bt-dualboot-sync/sync.lock` (manual runs wait up to 2 seconds before exiting with `EXIT_BUSY = 2`).

## Requirements and initial pairing

- Ubuntu with `systemd`, BlueZ, Python 3, and root (`sudo`) access.
- Windows on a readable, unencrypted NTFS partition sharing the same physical Bluetooth adapter MAC address.
- `chntpw` (provides `reged`) and `ntfs-3g` (installed automatically by `install.sh`).
- Classic BR/EDR Bluetooth devices sharing the same device MAC address in both operating systems.
- **Windows configuration required for Ubuntu-to-Windows writes:** Disable Windows Fast Startup (`HiberbootEnabled = 0`) and disable hibernation so `hiberfil.sys` is absent, then perform a full Windows shutdown (not Restart with Fast Startup, Sleep, or Hibernate).

### Initial setup and resolving first-time conflicts

Pair each device **once in Windows and once in Ubuntu** (Windows device registry entries are never created automatically). Because pairing in the second OS invalidates the first OS's key, the two stores will initially disagree with no prior baseline, and `bt-dualboot-sync` will report `needs_attention` without overwriting either side.

Resolve initial or ambiguous conflicts using one of these explicit flows:

1. **Optional bounded setup probe (`--probe`):**
   ```bash
   sudo bt-dualboot-sync --probe <DEVICE>
   ```
   Tests whether the stored Ubuntu classic link key authenticates a BR/EDR connection without initiating a new pairing. Probes never run automatically from `--status`, `--dry-run`, `--boot`, `--shutdown`, or routine syncs. A failed probe (`br-connection-key-missing`, device powered off/unavailable, unproven key usage, or new pairing) leaves the device in `needs_attention` and **never** assumes the Windows key is valid.
2. **Explicit per-device choice (`--choose`):**
   First preview the resolution (read-only; prints redacted `sha256:...` fingerprints and a `--preview-token`):
   ```bash
   sudo bt-dualboot-sync --choose <DEVICE> --source windows|ubuntu
   ```
   Then commit using the preview token (and optional expected fingerprints):
   ```bash
   sudo bt-dualboot-sync --choose <DEVICE> --source windows|ubuntu --confirm --preview-token <TOKEN>
   ```
   On `--confirm`, the engine acquires `sync.lock` and revalidates both OS records, the persisted Windows installation identity, all Windows safety checks (for `--source ubuntu`) or BlueZ stop/restore coordination (for `--source windows`), and the preview fingerprints—aborting with `needs_attention` if anything changed between preview and commit.

## Installation and upgrade

Clone the repository and run the installer as root:

```bash
git clone https://github.com/Aragami007/bt-dualboot-sync.git
cd bt-dualboot-sync
sudo ./install.sh
```

What `sudo ./install.sh` does:
1. Installs `chntpw` and `ntfs-3g` via `apt-get`.
2. Installs `/usr/local/sbin/bt-dualboot-sync`, `/usr/local/lib/bt-dualboot-sync/win_patch.py`, `/etc/systemd/system/bt-dualboot-sync.service`, and `/etc/systemd/system/bt-dualboot-sync-trigger.service`.
3. Removes any leftover `/var/lib/bt-dualboot-sync/uninstall-skip-stop` sentinel.
4. Runs `bt-dualboot-sync --install-init` (which implies `--no-restart` so active Bluetooth sessions are not dropped during install):
   - Tightens `/var/lib/bt-dualboot-sync` and `/var/lib/bt-dualboot-sync/backups` to `0o700` and state/settings/backup files to `0o600`.
   - **Upgrading from v2:** Migrates v2 state (`version < 4`) to v4 (`version = 4`), keeping prior v2 baseline keys **only** where corroborated by the current Ubuntu or Windows record. Uncorroborated v2 baselines are dropped so stale history cannot authorize an overwrite. Malformed or unreadable state files are quarantined to `state.json.corrupt-<timestamp>` and reported (`needs_attention`) rather than silently reset.
   - Persists the selected Windows partition identity (`UUID` / `PARTUUID`) and performs an initial reconciliation.
5. Reloads `systemd`, enables and restarts `bt-dualboot-sync.service` (arming the `ExecStop` shutdown hook for the current boot) and `bt-dualboot-sync-trigger.service` (starting the sleeping `inotify` watcher), and prints `bt-dualboot-sync --status`.

If `--install-init` updated any Ubuntu keys while BlueZ was running, restart Bluetooth once when convenient so BlueZ reloads the updated `info` files:

```bash
sudo systemctl restart bluetooth.service
```

## Configuration and commands

### CLI reference

```bash
# Diagnostics and preview (read-only; never mount Windows writable or modify files)
sudo bt-dualboot-sync --status
sudo bt-dualboot-sync --dry-run

# Manual synchronization
sudo bt-dualboot-sync                          # Two-way sync now (restarts bluetooth if Ubuntu keys changed)
sudo bt-dualboot-sync --no-restart             # Two-way sync without restarting bluetooth.service
sudo bt-dualboot-sync --pull-only              # One-shot pull-only sync (Windows -> Ubuntu only)
sudo bt-dualboot-sync --device /dev/nvme0n1p3  # Explicitly select/persist the Windows NTFS partition

# Persistent pull-only configuration (/var/lib/bt-dualboot-sync/settings.json)
sudo bt-dualboot-sync --set-pull-only          # Persist pull_only=true across all manual and automatic runs
sudo bt-dualboot-sync --unset-pull-only        # Disable persistent pull-only mode

# Conflict resolution and setup
sudo bt-dualboot-sync --probe [DEVICE]         # Bounded non-pairing authentication probe for Ubuntu key
sudo bt-dualboot-sync --choose DEVICE --source windows|ubuntu
sudo bt-dualboot-sync --choose DEVICE --source windows|ubuntu --confirm --preview-token TOKEN \
  [--expected-source sha256:...] [--expected-target sha256:...]

# Experimental Ubuntu record creation (excluded from validated support claims)
sudo bt-dualboot-sync --create                 # Create Ubuntu record from Windows-only key (Type=4, PINLength=0)

# Lifecycle and service entry points (invoked by systemd / installer)
sudo bt-dualboot-sync --boot                   # Boot run before BlueZ (~10s default budget)
sudo bt-dualboot-sync --shutdown               # Shutdown run after BlueZ (~10s default budget)
sudo bt-dualboot-sync --pairing-trigger        # One-shot export trigger (implies --no-restart; ~10s budget)
sudo bt-dualboot-sync --retry-pending          # One-shot scheduled retry for pending work (~10s budget)
sudo bt-dualboot-sync --watch-pairing [--settle-seconds 1.5]
                                               # Sleeping 2-level inotify watcher daemon
sudo bt-dualboot-sync --install-init           # Migrate state, record Windows volume, and run initial sync
```

Additional flags for testing and custom deployments:
- `--budget-seconds SECONDS`: Override the per-attempt wall-clock time budget (defaults to `10.0` seconds for `--boot`, `--shutdown`, `--pairing-trigger`, and `--retry-pending`).
- `--bt-dir PATH`: Override `/var/lib/bluetooth`.
- `--state-dir PATH`: Override `/var/lib/bt-dualboot-sync`.
- `--from {windows,ubuntu}` / `--yes`: Aliases for `--source` and `--confirm` in `--choose`.

### Status output and exit codes

`sudo bt-dualboot-sync --status` never prints raw link keys (all key references use redacted `sha256:<12-hex>` fingerprints) and reports:
- **Selected Windows installation:** Persisted `UUID`, `PARTUUID`, device path, and candidate partition status. If multiple Windows NTFS partitions exist and none matches the persisted identity, the engine stops and prompts for `--device <PART>`.
- **Windows write-safety gates (all 6 must pass for Windows writes):**
  1. `installation_identity` — unambiguous matching Windows volume identity.
  2. `mount_safety` — clean NTFS volume (`ntfsinfo -m`), safe driver (`ntfs3` or `ntfs-3g`), and no forbidden mount options (`force`, `remove_hiberfile`, `norecover`).
  3. `hive_clean` — valid `regf` magic, header checksum, and matching sequence numbers (`seq1 == seq2`).
  4. `control_set` — readable `Select\Current` mapping to an existing `ControlSet00N`.
  5. `fast_startup_disabled` — `ControlSet00N\Control\Session Manager\Power\HiberbootEnabled == 0`.
  6. `hiberfil_absent` — no `hiberfil.sys` on the Windows volume root.
- **Persistent settings and last sync timestamp:** Pull-only mode state (`pull_only: true/false`) and last successful synchronization time.
- **Per-device state:**
  - `in_sync` — Windows and Ubuntu keys match (connection state is reported separately from key agreement).
  - `export_pending` / `import_pending` — change detected and queued, with pending age, retry count, and blocking reason.
  - `needs_attention` — ambiguous disagreement, failed safety precondition on interrupted intent, dirty hive on pull, or corrupt state, along with the exact `--probe` / `--choose` remedy command.
  - `partially_supported` — classic `[LinkKey]` is present alongside BLE sections (`[LongTermKey]`, `[IdentityResolvingKey]`, etc.); classic key sync works, but BLE credentials are not synced.
  - `unsupported` — BLE-only device (no classic `[LinkKey]`).

| Exit code | Constant | Meaning |
| --- | --- | --- |
| `0` | `EXIT_COMPLETE` / `EXIT_PENDING` | Everything in sync, or transient pending work recorded/scheduled cleanly |
| `1` | `EXIT_NEEDS_ATTENTION` | User intervention required (`--choose`, `--device`, corrupt state, or unrecoverable intent) |
| `2` | `EXIT_BUSY` | Another `bt-dualboot-sync` instance holds `/var/lib/bt-dualboot-sync/sync.lock` |
| `3` | `EXIT_ERROR` | Unexpected runtime, argument, or environment error |

## How synchronization and pending retries work

### Decision rules

For each adapter/device pair (`<adapter_mac>/<device_mac>`), the engine evaluates the following rules in strict precedence order:

| Condition | Decision |
| --- | --- |
| Incomplete `write_intent` exists | Run conservative recovery (`recover_write_intent`) first; unresolved intents block writes to affected targets and report `needs_attention` |
| Records missing in one OS, invalid, BLE-only, or state unreadable | Report exact status (`windows_only`, `ubuntu_only`, `unsupported`, `needs_attention`); never guess or auto-recreate |
| Valid Windows and Ubuntu classic keys agree | Record matching baseline; clear only pending operations proven satisfied |
| Pending push still matches current Ubuntu source and Windows target fingerprints | Retry push to Windows (including after direct Ubuntu-to-Ubuntu reboots; boot snapshot equality never reverses a pending push into a pull) |
| Pending pull still matches current Windows source and Ubuntu target fingerprints | Retry pull to Ubuntu with BlueZ stop/restore coordination |
| Pending operation's source or target changed | Invalidate stale pending plan and reconcile fresh observations |
| Trusted baseline exists and exactly one OS differs | Copy from the changed OS to the unchanged OS (subject to safety gates / BlueZ coordination) |
| Current-boot Ubuntu pairing change observed (`U != boot_snapshot`) and Windows still matches validated session observation | Plan push to Windows and persist source/target fingerprints durably |
| Both sides differ from baseline, but a valid prior-session pending export proves the current Ubuntu key predates a newly changed Windows key | At `--boot` only (within sequential-OS assumptions and unchanged installation identity), permit pull from Windows and report the superseded candidate |
| No trustworthy evidence resolves the disagreement | Mark `needs_attention` and perform **no writes** |

### Lifecycle triggers and pending backoff (`5s -> 30s -> 2m -> 10m + jitter`)

- **Boot (`--boot`):** Runs via `bt-dualboot-sync.service` (`Before=bluetooth.service`) with a ~10-second budget. Records the current-boot Ubuntu snapshot even if Windows is unavailable.
- **Pairing watcher (`--watch-pairing` -> `--pairing-trigger`):** `bt-dualboot-sync-trigger.service` watches `/var/lib/bluetooth`, `<adapter>`, and `<adapter>/<device>` directories using Linux `inotify` (`ctypes` + `select.poll(-1)`). It blocks with `0.0%` CPU and zero disk I/O when idle, coalesces completed `info` writes over a `1.5s` settle window (capped at `10s`), ignores self-generated imports, and invokes `bt-dualboot-sync --pairing-trigger` (which never restarts Bluetooth).
- **Shutdown (`--shutdown`):** Runs via `bt-dualboot-sync.service` (`ExecStop`, after `bluetooth.service` stops) with a ~10-second budget and a 2-second commit reserve so new hive writes are not started immediately before the deadline.
- **Pending-only scheduled retries (`--retry-pending`):** When a push or pull is blocked by a transient failure (for example, the Windows partition is busy, temporarily unmountable, blocked by Fast Startup / `hiberfil.sys`, or another run held `sync.lock`), the engine persists the pending operation and schedules a one-shot transient systemd timer (`bt-dualboot-sync-retry.timer` -> `bt-dualboot-sync-retry.service`) using the bounded backoff schedule:
  1. Attempt 1: **`5` seconds**
  2. Attempt 2: **`30` seconds**
  3. Attempt 3: **`2` minutes (`120` seconds)**
  4. Attempt 4+: **`10` minutes (`600` seconds) + random jitter (`0..60` seconds)**
  Each retry revalidates all source/target fingerprints and safety gates through the shared engine and lock. Scheduled timers are cancelled immediately when synchronization completes, transitions to `needs_attention`, or is disabled by `--set-pull-only`. When nothing is pending, no timer runs.
- **Deduplicated journal output:** When everything is in sync, runs stay quiet. Blocked writes and `needs_attention` states log once per distinct cause (`journal_dedupe` in `state.json`) rather than spamming identical messages on every retry.

## Files, backups, and conservative recovery

| Path | Mode | Purpose |
| --- | --- | --- |
| `/usr/local/sbin/bt-dualboot-sync` | `0755` | Installed Python CLI and sync engine |
| `/usr/local/lib/bt-dualboot-sync/win_patch.py` | `0644` | Structural `regf` mapper, `reged -N` copy rehearsal, and in-place byte patcher |
| `/etc/systemd/system/bt-dualboot-sync.service` | `0644` | Oneshot boot (`ExecStart`) and shutdown (`ExecStop`) unit |
| `/etc/systemd/system/bt-dualboot-sync-trigger.service` | `0644` | Sleeping `inotify` pairing watcher unit (`--watch-pairing`) |
| `/var/lib/bt-dualboot-sync/state.json` | `0600` | Versioned v4 state (`baselines`, `pending`, `boot_observations`, `write_intent`, `windows_installation`) |
| `/var/lib/bt-dualboot-sync/settings.json` | `0600` | Persistent settings (`{"pull_only": true/false}`) |
| `/var/lib/bt-dualboot-sync/sync.lock` | `0600` | Exclusive `flock` lock file serializing all runs |
| `/var/lib/bt-dualboot-sync/backups/SYSTEM-*` | `0600` | Verified pre-write Windows `SYSTEM` hive backups (latest 5 kept; backups referenced by an incomplete `write_intent` are never pruned) |
| `/var/lib/bt-dualboot-sync/backups/linux-*/` | `0700`/`0600` | Verified pre-write backups of modified Ubuntu `/var/lib/bluetooth/<adapter>/<device>/info` files (latest 5 kept) |

> [!CAUTION]
> Pairing keys and `SYSTEM` registry backups contain sensitive credentials. Never commit them to Git or attach them to public issues.

### How automatic conservative recovery works (`recover_write_intent`)

Before modifying the live Windows `SYSTEM` hive, `bt-dualboot-sync` creates a verified private backup in `/var/lib/bt-dualboot-sync/backups/SYSTEM-<timestamp>` and flushes a durable `write_intent` to `state.json` recording:
- `installation_id`, hive path, file size, `regf` sequence numbers, and backup path.
- `untouched_sha256` (SHA-256 fingerprint of all hive bytes outside the targeted 16-byte key payload ranges).
- Exact structural target mappings (`adapter/device`, `vk_offset`, `payload_offset`, `length: 16`, `old_hex`, `new_hex`).

If a write is interrupted by a crash, timeout, or power loss, the next Ubuntu run executes `recover_write_intent` before normal reconciliation:
1. Revalidates all 6 Windows write-safety gates, installation identity, hive file size, clean `regf` header, structural value-to-offset mappings, and `untouched_sha256`.
2. **All-new bytes present:** Verifies full `reged -x` read-back and marks the intent complete.
3. **All-old bytes present:** Clears the unapplied intent so normal reconciliation can re-plan from current pairing state.
4. **Old/new byte mixture:** Repairs the targeted 16-byte payload in place **only** if every byte in each targeted range equals either its recorded `old_hex` or `new_hex` byte at that position, all untouched hive content matches `untouched_sha256`, and the current Ubuntu record still authorizes `new_hex`.
5. **Refusal on unknown changes:** If any safety check fails, if `untouched_sha256` or structural offsets shifted (for example, because Windows booted and modified the hive), or if any payload byte is neither `old_hex` nor `new_hex`, recovery refuses to write and marks the device `needs_attention`.
6. **Whole-hive backups are never restored automatically:** Automatically copying an older `SYSTEM-*` backup over the live Windows hive could wipe out unrelated Windows driver, service, or system changes made after the backup was taken.

### Manual inspection and recovery steps

If `sudo bt-dualboot-sync --status` reports `needs_attention` or an unresolved `write_intent`:

1. **Inspect current status and remedies:**
   ```bash
   sudo bt-dualboot-sync --status
   ```
   Review which device or safety check failed and check the suggested command.
2. **If power was lost mid-write and Windows booted before Ubuntu could recover:**
   - Windows may have observed a partially written 16-byte link key for that device and subsequently modified the `SYSTEM` hive (changing sequence numbers and `untouched_sha256`).
   - Do **not** overwrite the live `SYSTEM` hive with a whole-hive backup from `/var/lib/bt-dualboot-sync/backups/SYSTEM-*` once Windows has booted in between, unless you are deliberately performing bare-metal disaster recovery of a corrupted hive and accept losing intervening Windows registry changes.
   - Instead, either re-pair the affected Bluetooth device cleanly in Windows or Ubuntu, or shut down Windows cleanly (with Fast Startup disabled) and resolve the device explicitly in Ubuntu using `--choose`:
     ```bash
     sudo bt-dualboot-sync --choose <ADAPTER/DEVICE> --source ubuntu
     sudo bt-dualboot-sync --choose <ADAPTER/DEVICE> --source ubuntu --confirm --preview-token <TOKEN>
     ```
3. **Inspecting backups and state manually (root only):**
   ```bash
   sudo ls -la /var/lib/bt-dualboot-sync/ /var/lib/bt-dualboot-sync/backups/
   ```
   To inspect a backed-up Ubuntu `info` record:
   ```bash
   sudo ls -la /var/lib/bt-dualboot-sync/backups/linux-*/
   ```

## Unsupported configurations and known limitations

- **Windows hibernation (`hiberfil.sys`) and Fast Startup (`HiberbootEnabled != 0`):** Windows writes are refused whenever Fast Startup is enabled in the hive or `hiberfil.sys` exists on the Windows root volume. Refusing writes when `hiberfil.sys` exists is a conservative policy restriction (file presence alone does not prove an active suspended session, and the tool never deletes `hiberfil.sys` or mounts with `remove_hiberfile`). Pulls from a cleanly closed hive remain allowed.
- **BitLocker and encrypted volumes:** BitLocker-encrypted Windows partitions cannot be mounted directly without unlocking and are reported as unavailable.
- **Dirty volumes, dirty hives, and forced mounts:** The tool never uses `force`, `remove_hiberfile`, or `norecover` mount options, and refuses pre-existing writable mounts that lack verifiable clean-volume (`ntfsinfo -m`) and safe-option evidence without remounting the user's partition. Hives with mismatched sequence numbers (`seq1 != seq2`, indicating unreplayed `.LOG1`/`.LOG2` transaction logs) are refused for both pushes and pulls.
- **Windows booting before Ubuntu recovery after an interrupted write:** In-place registry byte patching (`O_RDWR` + `fsync`) is **not** power-loss atomic. If power fails during a write and Windows boots before Ubuntu runs `recover_write_intent`, Windows may see an incomplete link key; subsequent Ubuntu runs detect the intervening Windows boot and stop with `needs_attention` rather than overwriting the modified hive.
- **Incomplete dual-mode (BR/EDR + BLE) and BLE-only devices:** Only classic BR/EDR 16-byte link keys (`[LinkKey]`) are synchronized. BLE credentials (`[LongTermKey]`, `[IdentityResolvingKey]`, `[SlaveLongTermKey]`, `[PeripheralLongTermKey]`, `[LocalSignatureKey]`, `[RemoteSignatureKey]`) are not synchronized. Dual-mode devices with BLE sections report `partially_supported`; BLE-only devices report `unsupported`.
- **Concurrent VM raw-disk access and non-sequential OS usage:** Running the physical Windows partition inside a virtual machine from Ubuntu, editing hives externally, or restoring disk snapshots violates sequential-OS assumptions and is unsupported.
- **Differing MAC addresses, missing device records, and deletion sync:** Adapter and device MAC addresses must match in both operating systems. Each device must be paired once in each OS (except when experimental `--create` is explicitly invoked for Ubuntu). Removing a device in one OS leaves it reported as single-OS (`windows_only` or `ubuntu_only`); removals are never propagated and deleted records are never automatically recreated.
- **No automatic connection or audio takeover:** Key synchronization ensures both OSes agree on the link key; it never forcefully disconnects a device from a phone or another computer, and `--status` / `--dry-run` never probe connections.

## Uninstall

Run the uninstall script as root:

```bash
sudo ./uninstall.sh
```

What `sudo ./uninstall.sh` does:
1. Creates `/var/lib/bt-dualboot-sync/uninstall-skip-stop` (`0o600`) **before** stopping `bt-dualboot-sync.service`, making `ExecStop` (`--shutdown`) a clean no-op so uninstalling never triggers a surprise shutdown sync.
2. Stops, disables, and resets `bt-dualboot-sync-trigger.service`, `bt-dualboot-sync-retry.timer`, `bt-dualboot-sync-retry.service`, `bt-dualboot-sync-retry-next.timer`, `bt-dualboot-sync-retry-next.service`, and `bt-dualboot-sync.service`.
3. Removes the systemd unit files, `.wants/` symlinks, `/usr/local/sbin/bt-dualboot-sync`, and `/usr/local/lib/bt-dualboot-sync`, then runs `systemctl daemon-reload` so no active hook points at a removed binary.

By default, `/var/lib/bt-dualboot-sync/` (state, settings, and backups) is preserved. To remove all state, settings, and backups as well, pass `--purge`:

```bash
sudo ./uninstall.sh --purge
```

## Development and validation

Every CLI and systemd entry point calls `run_sync(args, env)` against an injectable `Env` seam (Ubuntu and state stores, Windows mounting, BlueZ control, clock, kernel boot ID, connection probe, retry scheduler, and registry-tool runner), allowing full end-to-end tests against disposable synthetic stores without root or real hardware.

Run the unprivileged synthetic test suite (`193` tests; requires `reged` from `chntpw`):

```bash
python3 -W ignore::ResourceWarning -m unittest discover -s tests -t . -v
```

Run the unprivileged disposable NTFS image and local in-place patch self-test:

```bash
python3 scripts/verify_ntfs_patch.py --self-test
```

Run syntax and repository-hygiene checks:

```bash
python3 -c "from pathlib import Path; compile(Path('bt-dualboot-sync').read_text(), 'bt-dualboot-sync', 'exec')"
bash -n install.sh uninstall.sh
```

See also:
- [`docs/acceptance-report.md`](docs/acceptance-report.md) — Issue #13 synthetic CI summary, target-laptop idle resource/latency measurements, and pending gates.
- [`docs/windows-patch-feasibility.md`](docs/windows-patch-feasibility.md) — Issue #7 `regf` structural mapping and `win_patch.py` rehearsal measurements.
- [`docs/pairing-trigger-spike.md`](docs/pairing-trigger-spike.md) — Issue #11 evaluation of BlueZ D-Bus vs. `systemd.path` vs. 2-level Linux `inotify`.
- [`docs/hardware-acceptance.md`](docs/hardware-acceptance.md) — Issue #14 manual execution guide and log template for root NTFS loop-mount verification (Gate A) and real dual-boot hardware acceptance (Gate B).
