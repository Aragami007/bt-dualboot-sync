#!/usr/bin/env python3
"""Controlled disposable NTFS image exercise for in-place Windows hive patching."""
import argparse
import os
import re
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
UNSAFE_MOUNT_OPTS = frozenset({"force", "remove_hiberfile", "norecover"})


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


def validate_secaudit_result(res):
    """Fail closed when ntfssecaudit fails (including rc==0 'Command failed' cases)."""
    combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
    if res.returncode != 0 or "command failed" in combined or "only possible as root" in combined:
        raise RuntimeError(f"ntfssecaudit failed (rc={res.returncode}): {(res.stderr or res.stdout or '').strip()}")
    lines = [
        ln.strip()
        for ln in (res.stdout or "").splitlines()
        if ln.strip()
        and not ln.strip().startswith("ntfssecaudit ")
        and ln.strip() != "No errors were found"
    ]
    if not lines:
        raise RuntimeError("ntfssecaudit produced no security descriptor output")
    return "\n".join(lines)


def _run_secaudit(args):
    return validate_secaudit_result(_run(["ntfssecaudit", *args], check=False))


def parse_ntfsinfo_record(text):
    """Parse `ntfsinfo -t -F <path> <image>` MFT identity and NTFS security metadata."""
    inode_m = re.search(r"^Dumping Inode (\d+)\b", text, re.M)
    seq_m = re.search(r"^MFT Record Seq\. Numb\.:\s*(\d+)\b", text, re.M)
    nlink_m = re.search(r"^Number of Hard Links:\s*(\d+)\b", text, re.M)
    if not (inode_m and seq_m and nlink_m):
        raise RuntimeError("ntfsinfo record missing MFT inode/sequence/link-count fields")

    std_sec = re.search(
        r"Dumping attribute \$STANDARD_INFORMATION \(0x10\).*?(?=^Dumping attribute |^End of inode reached|\Z)",
        text, re.S | re.M,
    )
    if not std_sec:
        raise RuntimeError("ntfsinfo record missing $STANDARD_INFORMATION")
    attr_m = re.search(r"File attributes:\s*(.+)$", std_sec.group(0), re.M)
    sec_id_m = re.search(r"Security ID:\s*(.+)$", std_sec.group(0), re.M)

    sd_sec = re.search(
        r"Dumping attribute \$SECURITY_DESCRIPTOR \(0x50\).*?(?=^Dumping attribute |^End of inode reached|\Z)",
        text, re.S | re.M,
    )
    sd_text = "\n".join(ln.rstrip() for ln in sd_sec.group(0).splitlines()).strip() if sd_sec else None
    sec_id = sec_id_m.group(1).strip() if sec_id_m else None
    if sec_id is None and sd_text is None:
        raise RuntimeError("ntfsinfo record missing both Security ID and $SECURITY_DESCRIPTOR")

    data_sec = re.search(
        r"Dumping attribute \$DATA \(0x80\).*?(?=^Dumping attribute |^End of inode reached|\Z)",
        text, re.S | re.M,
    )
    data_size_m = re.search(r"Data size:\s*(\d+)\b", data_sec.group(0), re.M) if data_sec else None
    if not data_size_m:
        raise RuntimeError("ntfsinfo record missing $DATA Data size")

    return {
        "inode": int(inode_m.group(1)),
        "mft_seq": int(seq_m.group(1)),
        "nlink": int(nlink_m.group(1)),
        "file_attributes": attr_m.group(1).strip() if attr_m else None,
        "security_id": sec_id,
        "security_descriptor": sd_text,
        "data_size": int(data_size_m.group(1)),
    }


def capture_unmounted_ntfs_record(img, ntfs_rel_path, require_secaudit=True):
    """Capture MFT identity & on-disk security descriptor from an unmounted NTFS image."""
    info_res = _run(["ntfsinfo", "-t", "-F", ntfs_rel_path, img])
    mft_record = parse_ntfsinfo_record(info_res.stdout)
    secaudit = _run_secaudit(["-v", img, ntfs_rel_path]) if require_secaudit else None
    return mft_record, secaudit


def capture_file_identity(path, mft_record=None, secaudit=None):
    """Capture mounted stat/xattr identity alongside unmounted MFT and ntfssecaudit evidence."""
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
        "mft_record": mft_record,
        "secaudit": secaudit,
    }


def assert_identity_preserved(before, after, require_security=True):
    """Verify file identity, mode, ownership, size, xattrs, and security descriptor (ignoring timestamps)."""
    for field in ("ino", "mode", "uid", "gid", "size", "nlink", "xattrs"):
        if before.get(field) != after.get(field):
            raise RuntimeError(
                f"file {field} changed across in-place patch: before={before.get(field)!r} after={after.get(field)!r}"
            )
    if require_security:
        for field in ("secaudit", "mft_record"):
            bval, aval = before.get(field), after.get(field)
            if not bval or not aval:
                raise RuntimeError(f"missing required NTFS security/MFT evidence for {field!r} (fail-closed)")
            if bval != aval:
                raise RuntimeError(f"NTFS {field} changed across in-place patch:\nbefore={bval!r}\nafter={aval!r}")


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
    """Unprivileged validation: mkfs.ntfs + ntfscp + ntfsinfo MFT/SD check, plus local in-place patch."""
    for tool in ("reged", "mkfs.ntfs", "ntfsinfo", "ntfscp"):
        if not shutil.which(tool):
            raise RuntimeError(f"required tool not found in PATH: {tool}")

    with tempfile.TemporaryDirectory(prefix="btsync-ntfs-selftest-") as td:
        hive_path = os.path.join(td, "SYSTEM")
        with open(hive_path, "wb") as f:
            f.write(build_disposable_hive_bytes())
        os.chmod(hive_path, 0o640)

        img = os.path.join(td, "disposable-ntfs.img")
        with open(img, "wb") as f:
            f.truncate(16 * 1024 * 1024)
        _run(["mkfs.ntfs", "-F", "-q", img])
        info = _run(["ntfsinfo", "-m", img]).stdout
        if "Volume Flags:" not in info:
            raise RuntimeError("ntfsinfo -m did not report Volume Flags on disposable NTFS image")
        _run(["ntfscp", img, hive_path, "/SYSTEM"])
        mft_rec, _ = capture_unmounted_ntfs_record(img, "/SYSTEM", require_secaudit=False)

        before_id = capture_file_identity(hive_path, mft_record=mft_rec)
        before_export = _export_hive(hive_path, os.path.join(td, "before.reg"))
        rehearsal = win_patch.rehearse_patch(hive_path, [TARGET_1, TARGET_2])
        win_patch.apply_in_place_patch(hive_path, rehearsal)
        after_id = capture_file_identity(hive_path, mft_record=mft_rec)
        assert_identity_preserved(before_id, after_id, require_security=False)
        _verify_patched_hive_contents(hive_path, before_export, rehearsal, td)

        print(
            f"PASS [self-test] mkfs.ntfs/ntfscp/ntfsinfo MFT(inode={mft_rec['inode']}) clean; in-place patch verified "
            f"(inode={after_id['ino']}, mode={oct(after_id['mode'])}, size={after_id['size']}, "
            f"changed_bytes={rehearsal.changed_byte_count}, untouched_sha256={rehearsal.untouched_sha256[:16]}...). "
            "Note: real loop-mount NTFS and ntfssecaudit verification requires root."
        )


def _proc_mount_opts(mnt):
    real_mnt = os.path.realpath(mnt)
    with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
        for line in f:
            fields = line.split()
            if len(fields) > 3 and fields[1].replace("\\040", " ") == real_mnt:
                return fields[2], fields[3].split(",")
    return None, []


def _mount_ntfs(img, mnt, driver):
    candidates = ["ntfs3", "ntfs-3g"] if driver == "auto" else [driver]
    last_err = ""
    for drv in candidates:
        opts = "loop,rw,permissions" if drv == "ntfs-3g" else "loop,rw,acl"
        res = _run(["mount", "-t", drv, "-o", opts, img, mnt], check=False)
        if res.returncode == 0:
            _fstype, active_opts = _proc_mount_opts(mnt)
            bad = [o for o in active_opts if o.lower() in UNSAFE_MOUNT_OPTS]
            if "rw" not in active_opts or "ro" in active_opts or bad:
                _run(["umount", mnt], check=False)
                raise RuntimeError(f"unsafe or non-rw mount options for {drv}: {active_opts}")
            return drv
        last_err = res.stderr.strip() or res.stdout.strip()
    raise RuntimeError(f"failed to loop-mount disposable NTFS image with {candidates}: {last_err}")


def run_ntfs_loop_exercise(image_size_mb=32, driver="auto", keep_artifacts=False):
    """Build disposable NTFS image, loop-mount, patch in-place, remount, and verify identity & security."""
    if os.geteuid() != 0:
        raise PermissionError(
            "root privileges are required to loop-mount a disposable NTFS image "
            "(run with sudo, or pass --self-test for unprivileged validation)."
        )
    for tool in ("reged", "mkfs.ntfs", "ntfsinfo", "ntfssecaudit", "mount", "umount"):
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
        ntfs_rel = "/" + rel_hive.replace(os.sep, "/")
        hive_path = os.path.join(mnt, rel_hive)
        os.makedirs(os.path.dirname(hive_path), exist_ok=True)
        with open(hive_path, "wb") as f:
            f.write(build_disposable_hive_bytes())
        os.chmod(hive_path, 0o640)
        _run(["sync"])
        _run(["umount", mnt])
        mounted = False

        _run_secaudit([img, "0640", ntfs_rel])
        before_mft, before_secaudit = capture_unmounted_ntfs_record(img, ntfs_rel, require_secaudit=True)

        used_drv = _mount_ntfs(img, mnt, used_drv)
        mounted = True
        before_id = capture_file_identity(hive_path, mft_record=before_mft, secaudit=before_secaudit)
        before_export = _export_hive(hive_path, os.path.join(td, "before.reg"))

        rehearsal = win_patch.rehearse_patch(hive_path, [TARGET_1, TARGET_2])
        win_patch.apply_in_place_patch(hive_path, rehearsal)
        _run(["sync"])
        _run(["umount", mnt])
        mounted = False

        dirty = _run(["ntfsinfo", "-m", img]).stdout
        if "DIRTY" in dirty.upper():
            raise RuntimeError("NTFS volume became dirty after unmount")
        after_mft, after_secaudit = capture_unmounted_ntfs_record(img, ntfs_rel, require_secaudit=True)

        _mount_ntfs(img, mnt, used_drv)
        mounted = True
        after_id = capture_file_identity(hive_path, mft_record=after_mft, secaudit=after_secaudit)
        assert_identity_preserved(before_id, after_id, require_security=True)
        _verify_patched_hive_contents(hive_path, before_export, rehearsal, td)

        print(
            f"PASS [ntfs-loop driver={used_drv}] inode={after_id['ino']} (mft={after_mft['inode']}), "
            f"mode={oct(after_id['mode'])}, size={after_id['size']}, xattrs={sorted(after_id['xattrs'])}, "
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
