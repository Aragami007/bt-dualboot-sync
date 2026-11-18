"""Pure-stdlib Windows regf parser, reged rehearsal validator, and in-place patcher."""
from dataclasses import dataclass
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile

DEFAULT_PREFIX = "HKEY_LOCAL_MACHINE\\SYSTEM"
DEFAULT_CMD_TIMEOUT = 10.0
REGF_HEADER_SIZE = 4096
REG_BINARY = 3
REG_DWORD = 4
KEY_LEN = 16
MAX_INLINE_LEN = 4
_VK_INLINE_BIT = 0x80000000
_NK_COMP_NAME = 0x0020
_VK_COMP_NAME = 0x0001
_INVALID_OFF = 0xFFFFFFFF
_MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")
_QUOTED_VAL_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"=(.+)$')
_HEX_VAL_RE = re.compile(r"^hex:([0-9a-fA-F,\s]+)$")


class PatchError(ValueError):
    """Fail-closed error raised on invalid hives, layouts, or rehearsal mismatches."""


@dataclass(frozen=True)
class PatchDescriptor:
    adapter: str
    device: str
    control_set: str
    vk_offset: int
    payload_offset: int
    old_bytes: bytes
    new_bytes: bytes


@dataclass(frozen=True)
class RehearsalResult:
    control_set: str
    hive_sha256: str
    untouched_sha256: str
    descriptors: tuple
    changed_byte_count: int
    hive_size: int


def normalize_mac(raw):
    """Normalize a MAC string (colon/hyphen-separated or plain) to 12 lowercase hex chars."""
    if not isinstance(raw, str):
        raise PatchError(f"invalid MAC address: {raw!r}")
    cleaned = raw.replace(":", "").replace("-", "").strip().lower()
    if not _MAC_RE.match(cleaned):
        raise PatchError(f"invalid MAC address: {raw!r}")
    return cleaned


def normalize_key_bytes(raw):
    """Normalize a 16-byte key (bytes or 32-char hex string) to exact 16 bytes."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        b = bytes(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if len(s) != 32:
            raise PatchError("key hex string must be 32 characters")
        try:
            b = bytes.fromhex(s)
        except ValueError as exc:
            raise PatchError(f"invalid hex key: {exc}") from exc
    else:
        raise PatchError(f"unsupported key type: {type(raw).__name__}")
    if len(b) != KEY_LEN:
        raise PatchError(f"key must be {KEY_LEN} bytes, got {len(b)}")
    return b


def untouched_fingerprint(hive_bytes, descriptors):
    """Compute SHA-256 over all hive bytes excluding targeted 16-byte payload ranges."""
    ranges = sorted((d.payload_offset, d.payload_offset + KEY_LEN) for d in descriptors)
    h = hashlib.sha256()
    pos = 0
    for start, end in ranges:
        if start < pos or end > len(hive_bytes):
            raise PatchError("invalid or overlapping payload range for fingerprint")
        h.update(hive_bytes[pos:start])
        pos = end
    h.update(hive_bytes[pos:])
    return h.hexdigest()


def _header_checksum_ok(head):
    stored = struct.unpack_from("<I", head, 0x1FC)[0]
    x = 0
    for (v,) in struct.iter_unpack("<I", head[:0x1FC]):
        x ^= v
    if stored == x:
        return True
    if x == 0 and stored == 1:
        return True
    if x == 0xFFFFFFFF and stored == 0xFFFFFFFE:
        return True
    return False


def _validate_regf_header(data):
    """Validate 4096-byte regf header and return (root_off, hbins_size, seq1, seq2)."""
    if len(data) < REGF_HEADER_SIZE * 2:
        raise PatchError(f"hive too small ({len(data)} bytes)")
    head = data[:REGF_HEADER_SIZE]
    if head[0:4] != b"regf":
        raise PatchError("invalid regf magic")
    seq1, seq2 = struct.unpack_from("<II", head, 4)
    if seq1 != seq2:
        raise PatchError(f"hive sequence numbers mismatched ({seq1} != {seq2})")
    major, minor, ftype, fformat = struct.unpack_from("<IIII", head, 0x14)
    if major != 1 or not (3 <= minor <= 6) or ftype != 0 or fformat != 1:
        raise PatchError(f"unsupported regf header version/type ({major}.{minor}, type={ftype}, fmt={fformat})")
    if not _header_checksum_ok(head):
        raise PatchError("regf header checksum mismatch")
    root_off, hbins_size, _cluster = struct.unpack_from("<III", head, 0x24)
    if hbins_size < REGF_HEADER_SIZE or hbins_size % REGF_HEADER_SIZE != 0:
        raise PatchError(f"invalid hbins_size ({hbins_size})")
    if REGF_HEADER_SIZE + hbins_size != len(data):
        raise PatchError(f"hive size mismatch: header expects {REGF_HEADER_SIZE + hbins_size}, got {len(data)}")
    return root_off, hbins_size


def _parse_hbin_ranges(data):
    """Validate all hbin headers and return sorted list of (hb_start, hb_end) file offsets."""
    ranges = []
    pos = REGF_HEADER_SIZE
    end = len(data)
    while pos < end:
        if pos + 0x20 > end or data[pos:pos + 4] != b"hbin":
            raise PatchError(f"invalid or compressed hbin header at 0x{pos:x}")
        rel_off, hb_size = struct.unpack_from("<II", data, pos + 4)
        if rel_off != pos - REGF_HEADER_SIZE:
            raise PatchError(f"hbin offset mismatch at 0x{pos:x}: {rel_off}")
        if hb_size < REGF_HEADER_SIZE or hb_size % REGF_HEADER_SIZE != 0 or pos + hb_size > end:
            raise PatchError(f"invalid hbin size {hb_size} at 0x{pos:x}")
        ranges.append((pos, pos + hb_size))
        pos += hb_size
    return ranges


def _read_cell(data, hbin_ranges, rel_off):
    """Read an allocated cell at offset relative to 0x1000. Returns (file_off, payload_memoryview)."""
    if rel_off == _INVALID_OFF:
        raise PatchError("null cell offset")
    file_off = REGF_HEADER_SIZE + rel_off
    hb = next(((s, e) for s, e in hbin_ranges if s <= file_off < e), None)
    if hb is None or file_off < hb[0] + 0x20 or file_off + 4 > hb[1]:
        raise PatchError(f"cell offset 0x{file_off:x} outside valid hbin cell area")
    raw_size = struct.unpack_from("<i", data, file_off)[0]
    if raw_size >= 0:
        raise PatchError(f"unallocated or zero-size cell at 0x{file_off:x} (size={raw_size})")
    cell_size = -raw_size
    if cell_size < 8 or cell_size % 8 != 0 or file_off + cell_size > hb[1]:
        raise PatchError(f"invalid cell size {cell_size} at 0x{file_off:x}")
    return file_off, memoryview(data)[file_off + 4 : file_off + cell_size]


def _decode_name(raw_bytes, compressed):
    try:
        return bytes(raw_bytes).decode("latin-1" if compressed else "utf-16-le")
    except UnicodeDecodeError as exc:
        raise PatchError(f"invalid registry name encoding: {exc}") from exc


def _parse_nk(data, hbin_ranges, rel_off):
    file_off, cell = _read_cell(data, hbin_ranges, rel_off)
    if len(cell) < 0x4C or cell[0:2] != b"nk":
        raise PatchError(f"expected nk cell at 0x{file_off:x}")
    flags = struct.unpack_from("<H", cell, 0x02)[0]
    subkey_count = struct.unpack_from("<I", cell, 0x14)[0]
    subkey_list_off = struct.unpack_from("<I", cell, 0x1C)[0]
    value_count = struct.unpack_from("<I", cell, 0x24)[0]
    value_list_off = struct.unpack_from("<I", cell, 0x28)[0]
    name_len = struct.unpack_from("<H", cell, 0x48)[0]
    if 0x4C + name_len > len(cell):
        raise PatchError(f"truncated nk name at 0x{file_off:x}")
    name = _decode_name(cell[0x4C : 0x4C + name_len], bool(flags & _NK_COMP_NAME))
    return {
        "file_off": file_off,
        "name": name,
        "subkey_count": subkey_count,
        "subkey_list_off": subkey_list_off,
        "value_count": value_count,
        "value_list_off": value_list_off,
    }


def _collect_subkey_offsets(data, hbin_ranges, list_off, visited, depth=0):
    if depth > 16:
        raise PatchError("subkey list nesting too deep")
    if list_off in visited:
        raise PatchError("cycle in subkey list")
    visited.add(list_off)
    file_off, cell = _read_cell(data, hbin_ranges, list_off)
    if len(cell) < 4:
        raise PatchError(f"truncated subkey list at 0x{file_off:x}")
    sig = bytes(cell[0:2])
    count = struct.unpack_from("<H", cell, 2)[0]
    if sig in (b"lh", b"lf"):
        if 4 + count * 8 > len(cell):
            raise PatchError(f"truncated {sig.decode()} list at 0x{file_off:x}")
        return [struct.unpack_from("<I", cell, 4 + i * 8)[0] for i in range(count)]
    if sig == b"li":
        if 4 + count * 4 > len(cell):
            raise PatchError(f"truncated li list at 0x{file_off:x}")
        return [struct.unpack_from("<I", cell, 4 + i * 4)[0] for i in range(count)]
    if sig == b"ri":
        if 4 + count * 4 > len(cell):
            raise PatchError(f"truncated ri list at 0x{file_off:x}")
        out = []
        for i in range(count):
            sub_off = struct.unpack_from("<I", cell, 4 + i * 4)[0]
            out.extend(_collect_subkey_offsets(data, hbin_ranges, sub_off, visited, depth + 1))
        return out
    raise PatchError(f"unsupported subkey list signature {sig!r} at 0x{file_off:x}")


def _find_subkey(data, hbin_ranges, nk, target_name):
    if nk["subkey_count"] == 0 or nk["subkey_list_off"] == _INVALID_OFF:
        raise PatchError(f"key {nk['name']!r} has no subkeys (looking for {target_name!r})")
    offsets = _collect_subkey_offsets(data, hbin_ranges, nk["subkey_list_off"], set())
    if len(offsets) != nk["subkey_count"]:
        raise PatchError(
            f"subkey count mismatch under {nk['name']!r}: expected {nk['subkey_count']}, found {len(offsets)}"
        )
    matches = []
    want = target_name.lower()
    for off in offsets:
        child = _parse_nk(data, hbin_ranges, off)
        if child["name"].lower() == want:
            matches.append(child)
    if not matches:
        raise PatchError(f"missing registry key {target_name!r} under {nk['name']!r}")
    if len(matches) > 1:
        raise PatchError(f"duplicate registry key {target_name!r} under {nk['name']!r}")
    return matches[0]


def _navigate_path(data, hbin_ranges, start_nk, parts):
    cur = start_nk
    for part in parts:
        cur = _find_subkey(data, hbin_ranges, cur, part)
    return cur


def _key_values(data, hbin_ranges, nk):
    if nk["value_count"] == 0 or nk["value_list_off"] == _INVALID_OFF:
        return []
    vlist_off, vlist_cell = _read_cell(data, hbin_ranges, nk["value_list_off"])
    if len(vlist_cell) < 4 * nk["value_count"]:
        raise PatchError(f"truncated value list at 0x{vlist_off:x}")
    out = []
    for i in range(nk["value_count"]):
        vk_rel = struct.unpack_from("<I", vlist_cell, i * 4)[0]
        vk_file_off, vk_cell = _read_cell(data, hbin_ranges, vk_rel)
        if len(vk_cell) < 0x14 or vk_cell[0:2] != b"vk":
            raise PatchError(f"expected vk cell at 0x{vk_file_off:x}")
        name_len, data_len, data_off, data_type, flags, _spare = struct.unpack_from("<HIIIHH", vk_cell, 0x02)
        if 0x14 + name_len > len(vk_cell):
            raise PatchError(f"truncated vk name at 0x{vk_file_off:x}")
        name = "" if name_len == 0 else _decode_name(vk_cell[0x14 : 0x14 + name_len], bool(flags & _VK_COMP_NAME))
        out.append({
            "name": name,
            "vk_offset": vk_file_off,
            "data_len": data_len,
            "data_off": data_off,
            "data_type": data_type,
        })
    return out


def _find_value(data, hbin_ranges, nk, target_name):
    want = target_name.lower()
    matches = [v for v in _key_values(data, hbin_ranges, nk) if v["name"].lower() == want]
    if not matches:
        raise PatchError(f"missing registry value {target_name!r} under {nk['name']!r}")
    if len(matches) > 1:
        raise PatchError(f"duplicate registry value {target_name!r} under {nk['name']!r}")
    return matches[0]


def _read_dword_value(data, hbin_ranges, vk):
    if vk["data_type"] != REG_DWORD:
        raise PatchError(f"expected REG_DWORD for {vk['name']!r}, got type {vk['data_type']}")
    dlen = vk["data_len"]
    if dlen & _VK_INLINE_BIT:
        if (dlen & 0x7FFFFFFF) != 4:
            raise PatchError(f"invalid inline REG_DWORD length for {vk['name']!r}")
        return vk["data_off"]
    if dlen != 4:
        raise PatchError(f"invalid REG_DWORD length {dlen} for {vk['name']!r}")
    _cell_off, payload = _read_cell(data, hbin_ranges, vk["data_off"])
    if len(payload) < 4:
        raise PatchError(f"truncated REG_DWORD data cell for {vk['name']!r}")
    return struct.unpack_from("<I", payload, 0)[0]


def _resolve_active_control_set(data, hbin_ranges, root_nk):
    select_nk = _find_subkey(data, hbin_ranges, root_nk, "Select")
    cur_vk = _find_value(data, hbin_ranges, select_nk, "Current")
    num = _read_dword_value(data, hbin_ranges, cur_vk)
    if num < 1:
        raise PatchError(f"invalid Select\\Current value: {num}")
    return f"ControlSet{num:03d}"


def map_hive_targets(hive_bytes, targets, expected_control_set=None):
    """Map targeted classic keys in a regf hive to exact PatchDescriptors and untouched SHA-256.

    targets: sequence of (adapter, device, new_key_bytes_or_hex)
    Returns (tuple[PatchDescriptor, ...], untouched_sha256_hex).
    """
    if not targets:
        raise PatchError("at least one target is required")
    normalized = []
    seen_targets = set()
    for adapter, device, new_key in targets:
        a = normalize_mac(adapter)
        d = normalize_mac(device)
        if (a, d) in seen_targets:
            raise PatchError(f"duplicate target ({a}, {d})")
        seen_targets.add((a, d))
        normalized.append((a, d, normalize_key_bytes(new_key)))

    root_off, _hbins_size = _validate_regf_header(hive_bytes)
    hbin_ranges = _parse_hbin_ranges(hive_bytes)
    root_nk = _parse_nk(hive_bytes, hbin_ranges, root_off)
    control_set = _resolve_active_control_set(hive_bytes, hbin_ranges, root_nk)
    if expected_control_set is not None and control_set.lower() != expected_control_set.lower():
        raise PatchError(f"active ControlSet {control_set} != expected {expected_control_set}")

    keys_nk = _navigate_path(
        hive_bytes, hbin_ranges, root_nk, (control_set, "Services", "BTHPORT", "Parameters", "Keys")
    )

    descriptors = []
    used_ranges = []
    adapter_cache = {}
    for adapter, device, new_bytes in normalized:
        if adapter not in adapter_cache:
            adapter_cache[adapter] = _find_subkey(hive_bytes, hbin_ranges, keys_nk, adapter)
        vk = _find_value(hive_bytes, hbin_ranges, adapter_cache[adapter], device)
        if vk["data_type"] != REG_BINARY:
            raise PatchError(
                f"target {adapter}\\{device} has type {vk['data_type']}, expected REG_BINARY ({REG_BINARY})"
            )
        if vk["data_len"] & _VK_INLINE_BIT:
            raise PatchError(f"target {adapter}\\{device} uses inline vk storage, expected 16-byte resident payload")
        if vk["data_len"] != KEY_LEN:
            raise PatchError(f"target {adapter}\\{device} has length {vk['data_len']}, expected {KEY_LEN}")
        data_cell_off, payload = _read_cell(hive_bytes, hbin_ranges, vk["data_off"])
        if len(payload) < KEY_LEN:
            raise PatchError(f"target {adapter}\\{device} data cell smaller than {KEY_LEN} bytes")
        payload_offset = data_cell_off + 4
        if payload_offset < REGF_HEADER_SIZE or payload_offset + KEY_LEN > len(hive_bytes):
            raise PatchError(f"target {adapter}\\{device} payload offset out of range")
        for prev_start, prev_end in used_ranges:
            if not (payload_offset + KEY_LEN <= prev_start or payload_offset >= prev_end):
                raise PatchError(f"target {adapter}\\{device} overlaps another target payload range")
        used_ranges.append((payload_offset, payload_offset + KEY_LEN))
        old_bytes = bytes(hive_bytes[payload_offset : payload_offset + KEY_LEN])
        descriptors.append(
            PatchDescriptor(
                adapter=adapter,
                device=device,
                control_set=control_set,
                vk_offset=vk["vk_offset"],
                payload_offset=payload_offset,
                old_bytes=old_bytes,
                new_bytes=new_bytes,
            )
        )

    desc_tuple = tuple(descriptors)
    return desc_tuple, untouched_fingerprint(hive_bytes, desc_tuple)


def parse_reg_hex_16(raw_expr):
    """Parse a .reg `hex:...` expression into exact 16 bytes, or raise PatchError."""
    m = _HEX_VAL_RE.match(raw_expr.strip())
    if not m:
        raise PatchError(f"expected hex: value, got {raw_expr!r}")
    parts = [p for p in re.split(r"[,\s]+", m.group(1).strip()) if p]
    if len(parts) != KEY_LEN or any(len(p) != 2 for p in parts):
        raise PatchError(f"expected {KEY_LEN} hex bytes, got {len(parts)}")
    try:
        return bytes(int(p, 16) for p in parts)
    except ValueError as exc:
        raise PatchError(f"invalid hex byte in {raw_expr!r}: {exc}") from exc


def _unfold_reg_lines(text):
    """Split .reg text into logical lines, unfolding `\\` continuations and rejecting truncation."""
    raw_lines = text.lstrip("\ufeff").splitlines()
    logical = []
    buf = ""
    continuing = False
    for raw in raw_lines:
        line = raw.rstrip("\r")
        if continuing:
            chunk = line.lstrip(" \t")
            if chunk.endswith("\\"):
                buf += chunk[:-1]
            else:
                buf += chunk
                logical.append(buf)
                buf = ""
                continuing = False
        elif line.endswith("\\"):
            buf = line[:-1]
            continuing = True
        else:
            logical.append(line)
    if continuing:
        raise PatchError("truncated line continuation in registry export")
    return logical


def _unescape_reg_name(raw_name):
    return raw_name.replace('\\"', '"').replace("\\\\", "\\")


def parse_full_reg_export(text, expected_prefix=DEFAULT_PREFIX):
    """Strictly parse a full .reg export into {section_lower: {val_name_lower: raw_val}}."""
    if not text or not text.strip():
        raise PatchError("empty registry export")
    lines = _unfold_reg_lines(text)
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines):
        raise PatchError("empty registry export")
    header = lines[idx].strip()
    if not (header.startswith("Windows Registry Editor Version ") or header == "REGEDIT4"):
        raise PatchError(f"invalid registry export header: {header!r}")
    idx += 1

    sections = {}
    cur_sec = None
    pfx_lower = expected_prefix.lower() if expected_prefix else None
    for raw in lines[idx:]:
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            if not line.endswith("]") or len(line) < 3:
                raise PatchError(f"truncated or invalid registry section: {line!r}")
            sec_path = line[1:-1]
            if pfx_lower and not (sec_path.lower() == pfx_lower or sec_path.lower().startswith(pfx_lower + "\\")):
                raise PatchError(f"registry section outside prefix {expected_prefix!r}: {sec_path!r}")
            cur_sec = sec_path.lower()
            sections.setdefault(cur_sec, {})
            continue
        if cur_sec is None:
            raise PatchError(f"registry value outside section: {line!r}")
        if line.startswith("@="):
            sections[cur_sec][""] = line[2:].strip()
            continue
        m = _QUOTED_VAL_RE.match(line)
        if not m:
            raise PatchError(f"malformed registry value line: {line!r}")
        val_name = _unescape_reg_name(m.group(1)).lower()
        sections[cur_sec][val_name] = m.group(2).strip()
    if not sections:
        raise PatchError("registry export contains no sections")
    return sections


def validate_rehearsal_bytes(orig_bytes, rehearsed_bytes, descriptors):
    """Enforce length, 4 KiB header, sequence numbers, payload-only diffs, and new_bytes match."""
    if len(rehearsed_bytes) != len(orig_bytes):
        raise PatchError(f"hive length changed during rehearsal: {len(orig_bytes)} -> {len(rehearsed_bytes)}")
    if rehearsed_bytes[:REGF_HEADER_SIZE] != orig_bytes[:REGF_HEADER_SIZE]:
        raise PatchError("4 KiB regf header block changed during rehearsal")
    s1, s2 = struct.unpack_from("<II", rehearsed_bytes, 4)
    if s1 != s2:
        raise PatchError(f"rehearsed hive sequence numbers mismatched ({s1} != {s2})")

    allowed = [(d.payload_offset, d.payload_offset + KEY_LEN) for d in descriptors]
    changed = 0
    for i, (b_old, b_new) in enumerate(zip(orig_bytes, rehearsed_bytes)):
        if b_old != b_new:
            if not any(start <= i < end for start, end in allowed):
                raise PatchError(f"byte outside targeted 16-byte payloads changed at offset 0x{i:x}")
            changed += 1

    for d in descriptors:
        got = rehearsed_bytes[d.payload_offset : d.payload_offset + KEY_LEN]
        if got != d.new_bytes:
            raise PatchError(f"rehearsed payload at 0x{d.payload_offset:x} does not match target new_bytes")

    if untouched_fingerprint(rehearsed_bytes, descriptors) != untouched_fingerprint(orig_bytes, descriptors):
        raise PatchError("untouched-content fingerprint mismatch after rehearsal")
    return changed


def validate_export_diff(orig_export, after_export, descriptors, prefix=DEFAULT_PREFIX):
    """Verify full registry exports differ ONLY in the targeted classic key values."""
    if set(orig_export.keys()) != set(after_export.keys()):
        raise PatchError("registry section set changed during rehearsal")

    targeted = {}
    for d in descriptors:
        sec = f"{prefix}\\{d.control_set}\\Services\\BTHPORT\\Parameters\\Keys\\{d.adapter}".lower()
        targeted.setdefault(sec, {})[d.device.lower()] = d

    seen = set()
    for sec in orig_export:
        orig_vals = orig_export[sec]
        after_vals = after_export[sec]
        if set(orig_vals.keys()) != set(after_vals.keys()):
            raise PatchError(f"value set changed in section {sec!r}")
        sec_targets = targeted.get(sec, {})
        for vname, orig_raw in orig_vals.items():
            after_raw = after_vals[vname]
            if vname in sec_targets:
                d = sec_targets[vname]
                if parse_reg_hex_16(orig_raw) != d.old_bytes:
                    raise PatchError(f"pre-patch export mismatch for {sec}\\{vname}")
                if parse_reg_hex_16(after_raw) != d.new_bytes:
                    raise PatchError(f"post-patch export mismatch for {sec}\\{vname}")
                seen.add((sec, vname))
            elif orig_raw != after_raw:
                raise PatchError(f"unrelated registry value changed: {sec}\\{vname}")

    expected_keys = {(sec, vname) for sec, devs in targeted.items() for vname in devs}
    if seen != expected_keys:
        missing = expected_keys - seen
        raise PatchError(f"targeted value(s) missing from full export: {sorted(missing)}")


def _default_run(cmd, timeout=DEFAULT_CMD_TIMEOUT, **kw):
    return subprocess.run(
        cmd, check=False, text=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **kw
    )


def _export_full_hive(run_fn, hive_path, prefix, out_path):
    try:
        res = run_fn(["reged", "-x", hive_path, prefix, "\\", out_path], timeout=DEFAULT_CMD_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise PatchError(f"reged -x timed out after {exc.timeout}s") from exc
    if res.returncode != 0:
        raise PatchError(f"reged -x failed with code {res.returncode}: {res.stderr.strip()}")
    if not os.path.isfile(out_path):
        raise PatchError("reged -x did not produce output file")
    with open(out_path, encoding="utf-8", errors="replace") as f:
        return parse_full_reg_export(f.read(), expected_prefix=prefix)


def _build_reg_import(descriptors, prefix):
    by_sec = {}
    for d in descriptors:
        sec = f"{prefix}\\{d.control_set}\\Services\\BTHPORT\\Parameters\\Keys\\{d.adapter}"
        by_sec.setdefault(sec, []).append(d)
    lines = ["Windows Registry Editor Version 5.00", ""]
    for sec, descs in by_sec.items():
        lines.append(f"[{sec}]")
        for d in descs:
            hex_str = ",".join(f"{b:02x}" for b in d.new_bytes)
            lines.append(f'"{d.device}"=hex:{hex_str}')
        lines.append("")
    return "\n".join(lines) + "\n"


def rehearse_patch(hive_path, targets, run_fn=None, prefix=DEFAULT_PREFIX, expected_control_set=None):
    """Map targets, rehearse reged -I -C -N on a private copy, and validate byte & export invariants."""
    runner = run_fn or _default_run
    with open(hive_path, "rb") as f:
        orig_bytes = f.read()

    descriptors, fp = map_hive_targets(orig_bytes, targets, expected_control_set=expected_control_set)
    hive_sha256 = hashlib.sha256(orig_bytes).hexdigest()

    with tempfile.TemporaryDirectory(prefix="btsync-rehearse-") as td:
        orig_copy = os.path.join(td, "orig.SYSTEM")
        work_copy = os.path.join(td, "work.SYSTEM")
        in_reg = os.path.join(td, "in.reg")
        orig_reg = os.path.join(td, "orig.reg")
        after_reg = os.path.join(td, "after.reg")
        with open(orig_copy, "wb") as f:
            f.write(orig_bytes)
        shutil.copyfile(orig_copy, work_copy)
        with open(in_reg, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(_build_reg_import(descriptors, prefix))

        orig_export = _export_full_hive(runner, orig_copy, prefix, orig_reg)
        try:
            imp = runner(["reged", "-I", "-C", "-N", work_copy, prefix, in_reg], timeout=DEFAULT_CMD_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise PatchError(f"reged -I -C -N timed out after {exc.timeout}s") from exc
        if imp.returncode not in (0, 2) or "operation FAILED" in (imp.stdout or ""):
            raise PatchError(f"reged -I -C -N failed (rc={imp.returncode}): {(imp.stderr or imp.stdout or '').strip()}")

        with open(work_copy, "rb") as f:
            rehearsed_bytes = f.read()
        changed_count = validate_rehearsal_bytes(orig_bytes, rehearsed_bytes, descriptors)
        after_export = _export_full_hive(runner, work_copy, prefix, after_reg)
        validate_export_diff(orig_export, after_export, descriptors, prefix=prefix)

    return RehearsalResult(
        control_set=descriptors[0].control_set,
        hive_sha256=hive_sha256,
        untouched_sha256=fp,
        descriptors=descriptors,
        changed_byte_count=changed_count,
        hive_size=len(orig_bytes),
    )


def _changed_spans(payload_offset, old_bytes, new_bytes):
    """Yield (file_offset, bytes_slice) for contiguous changed runs within a 16-byte payload."""
    i = 0
    while i < len(old_bytes):
        if old_bytes[i] == new_bytes[i]:
            i += 1
            continue
        start = i
        while i < len(old_bytes) and old_bytes[i] != new_bytes[i]:
            i += 1
        yield payload_offset + start, new_bytes[start:i]


def _read_all_fd(fd):
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        b = os.read(fd, 65536)
        if not b:
            break
        chunks.append(b)
    return b"".join(chunks)


def apply_in_place_patch(hive_path, result):
    """Apply validated byte patches strictly in place (O_RDWR + seek + write + fsync + readback)."""
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(hive_path, flags)
    try:
        current = _read_all_fd(fd)
        if len(current) != result.hive_size or hashlib.sha256(current).hexdigest() != result.hive_sha256:
            raise PatchError("hive changed before in-place patch commit")
        if untouched_fingerprint(current, result.descriptors) != result.untouched_sha256:
            raise PatchError("untouched-content fingerprint mismatch before commit")
        for d in result.descriptors:
            if current[d.payload_offset : d.payload_offset + KEY_LEN] != d.old_bytes:
                raise PatchError(f"target bytes changed before commit at 0x{d.payload_offset:x}")

        for d in result.descriptors:
            for write_off, slice_bytes in _changed_spans(d.payload_offset, d.old_bytes, d.new_bytes):
                os.lseek(fd, write_off, os.SEEK_SET)
                written = 0
                while written < len(slice_bytes):
                    n = os.write(fd, slice_bytes[written:])
                    if n <= 0:
                        raise PatchError(f"short write at 0x{write_off:x}")
                    written += n

        os.fsync(fd)

        for d in result.descriptors:
            os.lseek(fd, d.payload_offset, os.SEEK_SET)
            readback = os.read(fd, KEY_LEN)
            if readback != d.new_bytes:
                raise PatchError(f"readback mismatch at 0x{d.payload_offset:x}")

        after_bytes = _read_all_fd(fd)
        if len(after_bytes) != result.hive_size:
            raise PatchError("hive size changed after in-place write")
        if untouched_fingerprint(after_bytes, result.descriptors) != result.untouched_sha256:
            raise PatchError("untouched-content fingerprint changed after in-place write")
    finally:
        os.close(fd)
