"""Pure-Python writer for synthetic Windows registry hives (regf format 1.3).

Fixtures are built from nothing but the arguments given, so tests are reproducible and
no personal hive, pairing key or machine data is ever needed (or allowed) in Git or CI.
The output is meant to be read and edited by the real `reged` tool (chntpw).
"""
import struct
from dataclasses import dataclass, field

REG_SZ, REG_BINARY, REG_DWORD = 1, 3, 4
_FILETIME = 132_000_000_000_000_000  # fixed, so output is byte-for-byte reproducible


def dword(n):
    return REG_DWORD, struct.pack("<I", n)


def binary(b):
    return REG_BINARY, bytes(b)


def sz(s):
    return REG_SZ, s.encode("utf-16-le") + b"\0\0"


@dataclass
class Key:
    name: str
    values: dict = field(default_factory=dict)    # value name -> (type, bytes)
    children: list = field(default_factory=list)  # list[Key]


class _Hbin:
    """One hbin whose cell offsets are relative to the first hbin (offset 0 = its header)."""

    def __init__(self):
        self.cells = bytearray()

    def alloc(self, data):
        off = 0x20 + len(self.cells)
        size = (4 + len(data) + 7) & ~7
        self.cells += struct.pack("<i", -size) + data + b"\0" * (size - 4 - len(data))
        return off

    def patch(self, off, pos, fmt, *vals):  # pos relative to the cell's data
        struct.pack_into(fmt, self.cells, off - 0x20 + 4 + pos, *vals)

    def to_bytes(self):
        total = (0x20 + len(self.cells) + 4095) & ~4095
        free = total - 0x20 - len(self.cells)
        body = bytes(self.cells) + (struct.pack("<i", free) + b"\0" * (free - 4) if free else b"")
        return b"hbin" + struct.pack("<II", 0, total) + b"\0" * 20 + body


def _name_hash(name):
    h = 0
    for ch in name.upper():
        h = (h * 37 + ord(ch)) & 0xFFFFFFFF
    return h


def _write_key(hb, key, parent, sk, root=False):
    name = key.name.encode("ascii")
    off = hb.alloc(b"nk" + b"\0" * (0x4C - 2 + 2 + len(name)))
    child_offs = [(c, _write_key(hb, c, off, sk)) for c in sorted(key.children, key=lambda c: c.name.upper())]
    lst = 0xFFFFFFFF
    if child_offs:
        lst = hb.alloc(b"lh" + struct.pack("<H", len(child_offs)) +
                       b"".join(struct.pack("<II", o, _name_hash(c.name)) for c, o in child_offs))
    vals = []
    for vname, (vtype, data) in key.values.items():
        vn = vname.encode("ascii")
        if len(data) <= 4:
            dlen, doff = 0x80000000 | len(data), int.from_bytes(data.ljust(4, b"\0"), "little")
        else:
            dlen, doff = len(data), hb.alloc(data)
        vals.append(hb.alloc(b"vk" + struct.pack("<HIIIHH", len(vn), dlen, doff, vtype, 1, 0) + vn))
    vlist = hb.alloc(b"".join(struct.pack("<I", v) for v in vals)) if vals else 0xFFFFFFFF
    hb.patch(off, 2, "<H", 0x2C if root else 0x20)
    hb.patch(off, 4, "<Q", _FILETIME)
    hb.patch(off, 0x10, "<I", parent)
    hb.patch(off, 0x14, "<II", len(child_offs), 0)          # stable, volatile sub-key counts
    hb.patch(off, 0x1C, "<II", lst, 0xFFFFFFFF)
    hb.patch(off, 0x24, "<II", len(vals), vlist)
    hb.patch(off, 0x2C, "<II", sk, 0xFFFFFFFF)               # security, class name
    hb.patch(off, 0x34, "<I", 2 * max([len(c.name) for c in key.children], default=0))
    hb.patch(off, 0x3C, "<I", 2 * max([len(v) for v in key.values], default=0))
    hb.patch(off, 0x40, "<I", max([len(d) for _, d in key.values.values()], default=0))
    hb.patch(off, 0x48, "<HH", len(name), 0)
    start = off - 0x20 + 4 + 0x4C
    hb.cells[start:start + len(name)] = name
    return off


def build_hive(root, clean=True):
    """Serialise a Key tree to regf bytes. clean=False leaves mismatched sequence numbers."""
    hb = _Hbin()
    sd = struct.pack("<BBHIIII", 1, 0, 0x8000, 0, 0, 0, 0)  # empty self-relative descriptor
    count = _count(root)
    sk = hb.alloc(b"sk" + struct.pack("<HIIII", 0, 0, 0, count, len(sd)) + sd)
    hb.patch(sk, 4, "<II", sk, sk)
    root_off = _write_key(hb, root, 0xFFFFFFFF, sk, root=True)
    hbins = hb.to_bytes()
    seq1 = 7
    seq2 = seq1 if clean else seq1 - 1
    head = bytearray(4096)
    head[0:4] = b"regf"
    struct.pack_into("<IIQIIII", head, 4, seq1, seq2, _FILETIME, 1, 3, 0, 1)
    struct.pack_into("<III", head, 0x24, root_off, len(hbins), 1)
    head[0x30:0x30 + 40] = "SYSTEM".encode("utf-16-le").ljust(40, b"\0")
    struct.pack_into("<I", head, 0x1FC, _checksum(head))
    return bytes(head) + hbins


def _count(key):
    return 1 + sum(_count(c) for c in key.children)


def _checksum(head):
    x = 0
    for (v,) in struct.iter_unpack("<I", bytes(head[:0x1FC])):
        x ^= v
    return x


def _path(*names, values=None, leaf_children=()):
    """Nested single-chain keys a\\b\\c; returns (top, bottom)."""
    keys = [Key(n) for n in names]
    for parent, child in zip(keys, keys[1:]):
        parent.children.append(child)
    keys[-1].values.update(values or {})
    keys[-1].children.extend(leaf_children)
    return keys[0], keys[-1]


def make_system_hive(current=1, control_sets=1, keys=None, hiberboot=0, clean=True):
    """A SYSTEM hive with Select, ControlSet001..00N, classic BTHPORT keys and Fast Startup.

    keys: {adapter(12 hex): {device(12 hex): 16-byte key}} (a dict as a device value becomes a
    sub-key of values, the shape BLE entries have). The same keys are placed in every control set.
    """
    root = Key("ROOT")
    root.children.append(Key("Select", {"Current": dword(current), "Default": dword(current),
                                        "Failed": dword(0), "LastKnownGood": dword(current)}))
    for n in range(1, control_sets + 1):
        cs = Key(f"ControlSet{n:03d}")
        cs.children.append(_path("Control", "Session Manager", "Power", values={"HiberbootEnabled": dword(hiberboot)})[0])
        adapters = []
        for adapter, devices in (keys or {}).items():
            a = Key(adapter)
            for dev, val in devices.items():
                if isinstance(val, dict):
                    a.children.append(Key(dev, {k: binary(v) for k, v in val.items()}))
                else:
                    a.values[dev] = binary(val)
            adapters.append(a)
        cs.children.append(_path("Services", "BTHPORT", "Parameters", "Keys", leaf_children=adapters)[0])
        root.children.append(cs)
    return build_hive(root, clean=clean)
