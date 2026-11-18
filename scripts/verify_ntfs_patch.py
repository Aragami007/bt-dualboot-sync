#!/usr/bin/env python3
"""Controlled disposable NTFS image exercise for in-place Windows hive patching."""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests.hive_builder import Key, binary, build_hive, dword, sz  # noqa: E402
import win_patch  # noqa: E402

TARGET_1 = ("00:11:22:33:44:55", "aa:bb:cc:dd:ee:ff", bytes(range(0x10, 0x20)))
TARGET_2 = ("66:77:88:99:aa:bb", "11:22:33:44:55:66", bytes(range(0x30, 0x40)))


def build_disposable_hive_bytes():
    """Build a synthetic multi-ControlSet hive with classic BT keys, BLE subkeys, and unrelated keys."""
    old_1 = bytes(range(0x00, 0x10))
    old_2 = bytes(range(0x20, 0x30))
    root = Key("ROOT")
    root.children.append(
        Key("Select", {"Current": dword(2), "Default": dword(2), "Failed": dword(0), "LastKnownGood": dword(2)})
    )
    for cs_num in (1, 2):
        cs = Key(f"ControlSet{cs_num:03d}")
        cs.children.append(
            Key(
                "Control",
                children=[
                    Key("ComputerName", children=[Key("ComputerName", {"ComputerName": sz("SYNTH-WIN")})]),
                    Key("Session Manager", children=[Key("Power", {"HiberbootEnabled": dword(0)})]),
                ],
            )
        )
        cs.children.append(
            Key(
                "Services",
                children=[
                    Key(
                        "BTHPORT",
                        children=[
                            Key(
                                "Parameters",
                                children=[
                                    Key(
                                        "Keys",
                                        children=[
                                            Key(
                                                "001122334455",
                                                values={"aabbccddeeff": binary(old_1)},
                                                children=[Key("998877665544", {"EDID": binary(bytes(range(8)))})],
                                            ),
                                            Key("66778899aabb", values={"112233445566": binary(old_2)}),
                                        ],
                                    )
                                ],
                            )
                        ],
                    ),
                    Key("Tcpip", children=[Key("Parameters", {"Hostname": sz("synth-host")})]),
                ],
            )
        )
        root.children.append(cs)
    return build_hive(root, clean=True)


def _run(cmd, check=True):
    res = subprocess.run(cmd, check=False, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and res.returncode != 0:
        raise RuntimeError(f"command failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr.strip()}")
    return res


def _read_xattrs(path):
    if not hasattr(os, "listxattr"):
        return {}
    out = {}
    try:
        names = sorted(os.listxattr(path))
    except OSError:
        return {}
    for name in names:
        try:
            out[name] = os.getxattr(path, name)
        except OSError:
            pass
    return out


def _read_secaudit(path):
    if not shutil.which("ntfssecaudit"):
        return None
    res = _run(["ntfssecaudit", "-v", path], check=False)
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def capture_file_identity(path, check_secaudit=True):
    """Capture inode, mode, ownership, size, link count, xattrs, and optional ntfssecaudit output."""
    st = os.stat(path)
    return {
        "ino": st.st_ino,
        "mode": st.st_mode,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "size": st.st_size,
        "nlink": st.st_nlink,
        "mtime_ns": st.st_mtime_ns,
        "xattrs": _read_xattrs(path),
        "secaudit": _read_secaudit(path) if check_secaudit else None,
    }


def assert_identity_preserved(before, after):
    """Verify file identity, mode, ownership, size, xattrs, and security descriptor (ignoring timestamps)."""
    for field in ("ino", "mode", "uid", "gid", "size", "nlink", "xattrs", "secaudit"):
        if before.get(field) != after.get(field):
            raise RuntimeError(
                f"file {field} changed across in-place patch: before={before.get(field)!r} after={after.get(field)!r}"
            )


def _export_hive(hive_path, out_reg):
    _run(["reged", "-x", hive_path, win_patch.DEFAULT_PREFIX, "\\", out_reg])
    with open(out_reg, encoding="utf-8", errors="replace") as f:
        return win_patch.parse_full_reg_export(f.read(), win_patch.DEFAULT_PREFIX)


def _verify_patched_hive_contents(hive_path, before_export, rehearsal, tmpdir):
    with open(hive_path, "rb") as f:
        after_bytes = f.read()
    if len(after_bytes) != rehearsal.hive_size:
        raise RuntimeError(f"hive size changed: {rehearsal.hive_size} -> {len(after_bytes)}")
    if after_bytes[4:8] != after_bytes[8:12]:
        raise RuntimeError("hive sequence numbers mismatched after patch")
    fp = win_patch.untouched_fingerprint(after_bytes, rehearsal.descriptors)
    if fp != rehearsal.untouched_sha256:
        raise RuntimeError("untouched-content fingerprint mismatch after patch")
    after_export = _export_hive(hive_path, os.path.join(tmpdir, "after_verify.reg"))
    win_patch.validate_export_diff(before_export, after_export, rehearsal.descriptors)
    return after_export


def run_self_test():
    """Unprivileged validation: mkfs.ntfs + ntfsinfo on sparse image, plus full local in-place patch check."""
    for tool in ("reged", "mkfs.ntfs", "ntfsinfo"):
        if not shutil.which(tool):
            raise RuntimeError(f"required tool not found in PATH: {tool}")

    with tempfile.TemporaryDirectory(prefix="btsync-ntfs-selftest-") as td:
        img = os.path.join(td, "disposable-ntfs.img")
        with open(img, "wb") as f:
            f.truncate(16 * 1024 * 1024)
        _run(["mkfs.ntfs", "-F", "-q", img])
        info = _run(["ntfsinfo", "-m", img]).stdout
        if "Volume Flags:" not in info:
            raise RuntimeError("ntfsinfo -m did not report Volume Flags on disposable NTFS image")
        if shutil.which("ntfssecaudit"):
            _run(["ntfssecaudit", "-a", img])

        hive_path = os.path.join(td, "SYSTEM")
        with open(hive_path, "wb") as f:
            f.write(build_disposable_hive_bytes())
        os.chmod(hive_path, 0o640)

        before_id = capture_file_identity(hive_path, check_secaudit=False)
        before_export = _export_hive(hive_path, os.path.join(td, "before.reg"))
        rehearsal = win_patch.rehearse_patch(hive_path, [TARGET_1, TARGET_2])
        win_patch.apply_in_place_patch(hive_path, rehearsal)
        after_id = capture_file_identity(hive_path, check_secaudit=False)
        assert_identity_preserved(before_id, after_id)
        _verify_patched_hive_contents(hive_path, before_export, rehearsal, td)

        print(
            f"PASS [self-test] mkfs.ntfs/ntfsinfo clean; in-place patch verified "
            f"(inode={after_id['ino']}, mode={oct(after_id['mode'])}, size={after_id['size']}, "
            f"changed_bytes={rehearsal.changed_byte_count}, untouched_sha256={rehearsal.untouched_sha256[:16]}...). "
            "Note: real loop-mount NTFS verification requires root."
        )


def _mount_ntfs(img, mnt, driver):
    if driver == "auto":
        candidates = ["ntfs3", "ntfs-3g"]
    else:
        candidates = [driver]
    last_err = ""
    for drv in candidates:
        opts = "loop,rw,permissions" if drv == "ntfs-3g" else "loop,rw,acl"
        res = _run(["mount", "-t", drv, "-o", opts, img, mnt], check=False)
        if res.returncode == 0:
            return drv
        res2 = _run(["mount", "-t", drv, "-o", "loop,rw", img, mnt], check=False)
        if res2.returncode == 0:
            return drv
        last_err = res2.stderr.strip() or res.stderr.strip()
    raise RuntimeError(f"failed to loop-mount disposable NTFS image with {candidates}: {last_err}")


def run_ntfs_loop_exercise(image_size_mb=32, driver="auto", keep_artifacts=False):
    """Build disposable NTFS image, loop-mount, patch in-place, remount, and verify identity & security."""
    if os.geteuid() != 0:
        raise PermissionError(
            "root privileges are required to loop-mount a disposable NTFS image "
            "(run with sudo, or pass --self-test for unprivileged validation)."
        )
    for tool in ("reged", "mkfs.ntfs", "ntfsinfo", "mount", "umount"):
        if not shutil.which(tool):
            raise RuntimeError(f"required tool not found in PATH: {tool}")

    td = tempfile.mkdtemp(prefix="btsync-ntfs-live-")
    mnt = os.path.join(td, "mnt")
    os.makedirs(mnt, exist_ok=True)
    img = os.path.join(td, "disposable-ntfs.img")
    mounted = False
    try:
        with open(img, "wb") as f:
            f.truncate(image_size_mb * 1024 * 1024)
        _run(["mkfs.ntfs", "-F", "-q", img])

        used_drv = _mount_ntfs(img, mnt, driver)
        mounted = True
        rel_hive = os.path.join("Windows", "System32", "config", "SYSTEM")
        hive_path = os.path.join(mnt, rel_hive)
        os.makedirs(os.path.dirname(hive_path), exist_ok=True)
        with open(hive_path, "wb") as f:
            f.write(build_disposable_hive_bytes())
        os.chmod(hive_path, 0o640)
        _run(["sync"])
        _run(["umount", mnt])
        mounted = False

        if shutil.which("ntfssecaudit"):
            _run(["ntfssecaudit", img, "0640", "/" + rel_hive.replace(os.sep, "/")], check=False)

        used_drv = _mount_ntfs(img, mnt, used_drv)
        mounted = True
        before_id = capture_file_identity(hive_path, check_secaudit=True)
        before_export = _export_hive(hive_path, os.path.join(td, "before.reg"))

        rehearsal = win_patch.rehearse_patch(hive_path, [TARGET_1, TARGET_2])
        win_patch.apply_in_place_patch(hive_path, rehearsal)
        _run(["sync"])
        _run(["umount", mnt])
        mounted = False

        dirty = _run(["ntfsinfo", "-m", img]).stdout
        if "DIRTY" in dirty.upper():
            raise RuntimeError("NTFS volume became dirty after unmount")

        _mount_ntfs(img, mnt, used_drv)
        mounted = True
        after_id = capture_file_identity(hive_path, check_secaudit=True)
        assert_identity_preserved(before_id, after_id)
        _verify_patched_hive_contents(hive_path, before_export, rehearsal, td)

        print(
            f"PASS [ntfs-loop driver={used_drv}] inode={after_id['ino']}, mode={oct(after_id['mode'])}, "
            f"size={after_id['size']}, xattrs={sorted(after_id['xattrs'])}, "
            f"changed_bytes={rehearsal.changed_byte_count}, untouched_sha256={rehearsal.untouched_sha256[:16]}..."
        )
    finally:
        if mounted:
            _run(["umount", mnt], check=False)
        if not keep_artifacts:
            shutil.rmtree(td, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="Run unprivileged image creation and in-place patch check")
    parser.add_argument("--image-size-mb", type=int, default=32, help="Disposable NTFS image size in MiB (default: 32)")
    parser.add_argument("--driver", choices=("auto", "ntfs3", "ntfs-3g"), default="auto", help="NTFS mount driver")
    parser.add_argument("--keep-artifacts", action="store_true", help="Keep disposable image directory on exit")
    args = parser.parse_args(argv)

    try:
        if args.self_test:
            run_self_test()
        else:
            run_ntfs_loop_exercise(
                image_size_mb=args.image_size_mb, driver=args.driver, keep_artifacts=args.keep_artifacts
            )
    except (PermissionError, RuntimeError, win_patch.PatchError, OSError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
