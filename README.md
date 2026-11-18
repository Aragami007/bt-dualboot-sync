# bt-dualboot-sync

Keep classic Bluetooth pairings synchronized between Windows and Ubuntu on a dual-boot computer.

The goal is seamless switching between operating systems without repeatedly pairing headphones, earbuds, or speakers. Both operating systems use the same Bluetooth adapter, but maintain separate pairing databases. Pairing again in one OS can leave the other OS with an obsolete link key.

## Project status

**Current version: v2, experimental.** This repository preserves the existing command-line tool and systemd boot/shutdown integration as the starting point for further development.

The current service runs once at Ubuntu startup and again at shutdown. It is **not yet a continuously running, event-driven background process**, and it cannot guarantee successful reconnection in every situation. The reliability improvements listed below are planned, not implemented.

## What works today

- Reads classic BR/EDR link keys from the Windows SYSTEM registry hive and Ubuntu BlueZ files.
- Compares both keys with the last synchronized key to infer which side changed.
- Copies Windows keys into existing Ubuntu device records.
- Updates existing Windows key values via `win_patch.py` in-place byte patching (rehearsed on a copy with `reged -N`, backed up privately, tracked with durable `write_intent`, and verified on read-back) only when all Windows safety gates pass (persisted installation identity, safe non-forced clean volume/mount, `HiberbootEnabled=0`, `hiberfil.sys` absent, clean hive header, and readable active `ControlSet`).
- Supports status, dry-run, pull-only (including persistent `--set-pull-only`), and optional creation of Ubuntu records.
- Backs up changed files privately (`0o700`/`0o600`), protects backups referenced by incomplete intents, and performs conservative interruption recovery (`recover_write_intent`) without ever automatically restoring whole-hive backups.

## Requirements and initial pairing

- Ubuntu with systemd, BlueZ, Python 3, and administrator access.
- Windows on a readable NTFS partition using the same Bluetooth adapter.
- `chntpw` (provides `reged`) and `ntfs-3g`; installed by the installer.
- Classic Bluetooth devices. BLE key synchronization is not implemented.
- Disable Windows Fast Startup and fully shut down Windows for Ubuntu-to-Windows updates. BitLocker-encrypted volumes are not supported by this tool.

Pair each device once in both operating systems. **For this version's first synchronization, pair in Windows last**, then fully shut down Windows and boot Ubuntu. With no saved baseline, conflicting keys default to Windows. This is a fallback policy, not proof that the Windows key is newer.

## Installation

Clone this repository using a GitHub account with access, then run:

```bash
git clone https://github.com/Aragami007/bt-dualboot-sync.git
cd bt-dualboot-sync
sudo ./install.sh
```

The installer installs dependencies, copies the executable, `win_patch.py`, and systemd unit, clears any leftover uninstall skip-stop flag, runs `--install-init` (migrating corroborated v2 state, tightening private `0o700`/`0o600` permissions, and recording the Windows installation), enables/starts the service, and prints `--status`. It is not a preview-only operation.

On an already-running Ubuntu session, `--install-init` runs with `--no-restart`. If it changes Ubuntu keys, restart Bluetooth afterward so BlueZ reloads them (this disconnects active Bluetooth devices):

```bash
sudo systemctl restart bluetooth.service
```

## Commands

```bash
sudo bt-dualboot-sync --status       # Show device state and proposed direction
sudo bt-dualboot-sync --dry-run      # Preview without changing pairing/state files
sudo bt-dualboot-sync                # Synchronize both directions now
sudo bt-dualboot-sync --pull-only     # Never update Windows
sudo bt-dualboot-sync --create        # Also create Windows-only records in Ubuntu
sudo bt-dualboot-sync --no-restart    # Suppress Bluetooth restart after Linux changes
sudo bt-dualboot-sync --device /dev/nvme0n1p3  # Example: select the actual Windows partition
```

`--status` and `--dry-run` may temporarily mount Windows read-only. `--pull-only` may still modify Ubuntu. `--create` is experimental: it builds a minimal record with a fixed link-key type and does not create Windows device records.

Inspect service activity:

```bash
systemctl status bt-dualboot-sync.service
journalctl -u bt-dualboot-sync.service -b
```

`active (exited)` is expected for the current oneshot service with `RemainAfterExit=yes`.

## How synchronization works

Ubuntu stores classic keys in `/var/lib/bluetooth/<adapter>/<device>/info`, under `[LinkKey]`. Windows stores them in its SYSTEM hive under the selected control set's `Services\BTHPORT\Parameters\Keys` branch.

Let W be the Windows key, U the Ubuntu key, and S the saved last synchronized key:

| State | Current action |
| --- | --- |
| W equals U | Record the matching baseline |
| U equals S, W differs | Copy Windows to Ubuntu |
| W equals S, U differs | Copy Ubuntu to Windows |
| No baseline, or both differ from S | Default to Windows to Ubuntu |
| Device exists only in Ubuntu | Leave it alone; pair once in Windows |
| Device exists only in Windows | Leave it alone unless `--create` is supplied |

Boot ordering (`--boot`) runs synchronization before Bluetooth starts. Shutdown ordering (`--shutdown`) runs it after Bluetooth stops. Both lifecycle runs default to a ~10-second attempt budget (`--budget-seconds`), use bounded subprocess timeouts, and avoid starting new commits near the deadline (note: no timing bound guarantees completion under sudden power loss or crashes). Manual runs restart active Bluetooth after changing Ubuntu keys unless `--no-restart` is supplied.

## Files and backups

| Path | Purpose |
| --- | --- |
| `/usr/local/sbin/bt-dualboot-sync` | Installed Python executable |
| `/usr/local/lib/bt-dualboot-sync/win_patch.py` | In-place Windows hive rehearsal and byte patch module |
| `/etc/systemd/system/bt-dualboot-sync.service` | Boot/shutdown service |
| `/var/lib/bt-dualboot-sync/state.json` | Versioned v4 state, baselines, boot observations, and pending intents |
| `/var/lib/bt-dualboot-sync/settings.json` | Persistent settings (such as pull-only mode) |
| `/var/lib/bt-dualboot-sync/backups/SYSTEM-*` | Windows hive backups; latest five retained |
| `/var/lib/bt-dualboot-sync/backups/linux-*/` | Backups of changed Ubuntu records |

Pairing keys and registry backups are sensitive. Do not commit or attach them to issues. There is no automated restore command yet; restoring an entire SYSTEM hive may also revert unrelated Windows configuration.

## Current limitations and known issues

- Missing or conflicting history silently favors Windows and can overwrite a working Ubuntu key. Status currently describes this fallback as Windows being newer.
- Pairing in Ubuntu is not synchronized immediately. An interrupted shutdown or unwritable Windows partition can leave Windows with an outdated key.
- **In-place Windows hive patches are not power-loss atomic, and Windows may boot before Ubuntu recovery runs.** If power is lost mid-write and Windows boots first, Windows may observe an incomplete key; subsequent Ubuntu recovery checks safety gates, identity, structural offsets, untouched-content fingerprint, recorded old/new byte alternatives, and current Ubuntu source authorization, refusing recovery (`needs_attention`, no write) on unknown bytes or intervening Windows changes. Whole-hive backups are never restored automatically.
- Concurrent runs serialize via `sync.lock`; an event-driven BlueZ pairing listener and systemd lifecycle updates are separate tasks.
- State corruption is treated as missing history. Registry export errors are not consistently distinguished from empty results.
- An existing `[LinkKey]` section without `Key=` is not repaired correctly.
- Backup creation can leave the state directory with broader permissions than intended. Explicit private-directory enforcement is pending.
- New devices normally require pairing once in each OS. BLE devices, differing device addresses, and automatic connection/audio recovery are unsupported.
- Automatic discovery selects the first Windows installation found. `--device` selects one for a manual invocation; there is no persistent configuration file yet.
- Some skipped or failed operations still end with a success-like message. A matching key does not verify a successful Bluetooth connection.

## Roadmap

1. Harden synchronization: explicit conflicts, single-instance locking, validated state, private backups, durable writes, stronger Windows checks, and verified recovery.
2. Coordinate Linux updates safely with BlueZ and fix installation/uninstallation lifecycle handling.
3. Add a small event-driven Ubuntu background service that detects completed pairing changes, debounces events, and retries pending updates with backoff.
4. Retain boot/shutdown synchronization as safeguards and add actionable diagnostics with optional bounded reconnection.
5. Test repeated Windows → Ubuntu → Windows transitions, re-pairing in either OS, unavailable storage, interrupted writes, and service restarts.
6. Investigate BLE support and, separately, a Windows companion for cases an Ubuntu-only service cannot handle.

## Development and validation

The executable uses Python's standard library. Every entry point (boot, shutdown, manual runs, `--status`) calls one engine, `run_sync(args, env)`; `Env` carries the Ubuntu and state stores, Windows mounting, BlueZ control, clock, boot identifier, connection probe and registry-tool execution, so tests can run complete syncs against disposable stores without touching real disks or Bluetooth.

Run the unprivileged synthetic suite (Python `unittest`; needs `reged` from `chntpw`, otherwise the registry-backed tests are skipped locally and fail in CI):

```bash
python3 -W ignore::ResourceWarning -m unittest discover -s tests -t . -v
```

Fixture hives are generated by `tests/hive_builder.py` (a pure-Python `regf` writer with `Select\Current`, `ControlSet001..00N`, `Services\BTHPORT\Parameters\Keys\<adapter>\<device>` and `HiberbootEnabled`) and are checked end to end with the real `reged`. GitHub Actions (`.github/workflows/ci.yml`) runs the same suite plus syntax checks without root.

Non-invasive syntax checks:

```bash
python3 -c "from pathlib import Path; compile(Path('bt-dualboot-sync').read_text(), 'bt-dualboot-sync', 'exec')"
bash -n install.sh uninstall.sh
```

Test registry writes only against disposable copies before hardware validation. Do not use real pairing keys or personal registry hives as repository fixtures; a repository test fails if a hive or local state file appears in the tree. Passing CI is not evidence of hardware compatibility.

## Uninstall

The uninstall script writes a temporary skip-stop flag so stopping the service suppresses stop-time synchronization, disables and removes the unit and installed files, and reloads systemd:

```bash
sudo ./uninstall.sh
```

State, settings, and backups remain in `/var/lib/bt-dualboot-sync/` by default; pass `--purge` to remove them too (`sudo ./uninstall.sh --purge`).
