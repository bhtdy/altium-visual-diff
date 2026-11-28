"""Dependency-free reader/writer for Microsoft Compound File Binary (OLE2) containers.

The reader keeps every physical detail (FAT/miniFAT, directory tree links, sector chains) in a
`Layout`. The writer can rebuild a byte-identical file from logical content plus that layout,
or fall back to a canonical layout when the logical content has been changed.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
FREESECT = 0xFFFFFFFF
ENDOFCHAIN = 0xFFFFFFFE
FATSECT = 0xFFFFFFFD
DIFSECT = 0xFFFFFFFC
MAXREG = 0xFFFFFFFA
NOSTREAM = 0xFFFFFFFF

TYPE_UNUSED, TYPE_STORAGE, TYPE_STREAM, TYPE_ROOT = 0, 1, 2, 5
SECTOR = 512
MINI = 64


class CfbError(Exception):
    pass


@dataclass
class Header:
    minor: int
    major: int
    byte_order: int
    sector_shift: int
    mini_shift: int
    reserved: bytes
    mini_cutoff: int
    clsid: bytes
    transaction_sig: int
    num_dir_sectors: int = 0


@dataclass
class Node:
    """A logical directory entry (storage, stream or root)."""

    path: str  # "" for the root, otherwise '/'-joined names
    name: str
    type: int
    clsid: bytes = b"\0" * 16
    state_bits: int = 0
    created: int = 0
    modified: int = 0
    data: bytes | None = None  # streams only
    children: list["Node"] = field(default_factory=list)


@dataclass
class Slot:
    """Physical facts about one directory slot."""

    index: int
    path: str | None  # None for an unused slot
    raw: bytes = b""  # full 128 bytes of an unused slot
    color: int = 0
    left: int = NOSTREAM
    right: int = NOSTREAM
    child: int = NOSTREAM
    start: int = 0
    size: int = 0  # only meaningful for non-stream slots (streams take len(data))


@dataclass
class Layout:
    sector_count: int
    dir_start: int
    mfat_start: int
    n_mfat: int
    difat_start: int
    n_difat: int
    fat_sectors: list[int]
    difat_sectors: list[int]
    fat: list[int]
    mfat: list[int]
    slots: list[Slot]
    patches: list[tuple[int, bytes]] = field(default_factory=list)


@dataclass
class Cfb:
    header: Header
    root: Node
    layout: Layout
    file_size: int


def sort_key(name: str) -> tuple[int, str]:
    return (len(name.encode("utf-16-le", "surrogatepass")) // 2, name.upper())


def walk(node: Node):
    """Depth first in tree order (siblings sorted), root first."""
    yield node
    for c in node.children:
        yield from walk(c)


# ----------------------------------------------------------------------------- reader


def _u32s(buf: bytes) -> tuple[int, ...]:
    return struct.unpack("<%dI" % (len(buf) // 4), buf)


def read(buf: bytes) -> Cfb:
    if buf[:8] != MAGIC:
        raise CfbError("not a compound file")
    (minor, major, bom, sshift, mshift) = struct.unpack_from("<HHHHH", buf, 0x18)
    if sshift != 9 or mshift != 6:
        raise CfbError("only 512 byte sector / 64 byte mini sector files are supported")
    reserved = buf[0x22:0x28]
    (n_dir, n_fat, dir_start, tsig, cutoff, mf_start, n_mf, difat_start, n_difat) = struct.unpack_from(
        "<IIIIIIIII", buf, 0x28
    )
    hdr = Header(minor, major, bom, sshift, mshift, reserved, cutoff, buf[0x08:0x18], tsig, n_dir)
    if len(buf) % SECTOR:
        raise CfbError("file size is not a whole number of sectors")
    n_sectors = len(buf) // SECTOR - 1

    def sector(i: int) -> bytes:
        return buf[(i + 1) * SECTOR : (i + 2) * SECTOR]

    difat = list(_u32s(buf[0x4C:0x200]))
    difat_sectors = []
    s = difat_start
    for _ in range(n_difat):
        difat_sectors.append(s)
        d = _u32s(sector(s))
        difat.extend(d[:-1])
        s = d[-1]
    fat_sectors = [x for x in difat if x != FREESECT][:n_fat]
    fat: list[int] = []
    for fs in fat_sectors:
        fat.extend(_u32s(sector(fs)))

    def chain(start: int) -> list[int]:
        out: list[int] = []
        seen = set()
        while start <= MAXREG:
            if start in seen or start >= len(fat):
                raise CfbError("corrupt FAT chain")
            seen.add(start)
            out.append(start)
            start = fat[start]
        return out

    def read_chain(start: int, size: int | None = None) -> bytes:
        data = b"".join(sector(i) for i in chain(start))
        return data if size is None else data[:size]

    dir_bytes = read_chain(dir_start)
    nodes: dict[int, Node] = {}
    slots: list[Slot] = []
    meta: dict[int, tuple[int, int, int, int, int]] = {}
    for i in range(len(dir_bytes) // 128):
        e = dir_bytes[i * 128 : (i + 1) * 128]
        etype = e[66]
        if etype == TYPE_UNUSED:
            slots.append(Slot(i, None, raw=bytes(e)))
            continue
        name_len = struct.unpack_from("<H", e, 64)[0]
        left, right, child = struct.unpack_from("<III", e, 68)
        (state, created, modified, start, size) = struct.unpack_from("<IQQIQ", e, 96)
        name = e[: max(name_len - 2, 0)].decode("utf-16-le", errors="surrogatepass")
        nodes[i] = Node("", name, etype, bytes(e[80:96]), state, created, modified)
        meta[i] = (left, right, child, start, size)
        slots.append(Slot(i, "", color=e[67], left=left, right=right, child=child, start=start, size=size))
    if 0 not in nodes or nodes[0].type != TYPE_ROOT:
        raise CfbError("missing root entry")
    reached = {0}

    def order(idx: int, out: list[int]) -> None:
        if idx == NOSTREAM or idx not in nodes:
            return
        order(meta[idx][0], out)
        out.append(idx)
        order(meta[idx][1], out)

    def build(parent_idx: int, prefix: str) -> None:
        kids: list[int] = []
        order(meta[parent_idx][2], kids)
        nodes[parent_idx].children = [nodes[k] for k in kids]
        for k in kids:
            n = nodes[k]
            n.path = prefix + n.name
            slots[k].path = n.path
            reached.add(k)
            if n.type == TYPE_STORAGE:
                build(k, n.path + "/")

    build(0, "")
    if reached != set(nodes):
        raise CfbError("directory entries not reachable from the root")
    root = nodes[0]

    root_start, root_size = meta[0][3], meta[0][4]
    mini_stream = read_chain(root_start, root_size) if root_start <= MAXREG else b""
    mfat: list[int] = []
    if mf_start <= MAXREG:
        mfat = list(_u32s(read_chain(mf_start)))

    def read_mini(start: int, size: int) -> bytes:
        out = []
        seen = set()
        while start <= MAXREG:
            if start in seen:
                raise CfbError("corrupt miniFAT chain")
            seen.add(start)
            out.append(mini_stream[start * MINI : (start + 1) * MINI])
            start = mfat[start]
        return b"".join(out)[:size]

    for i, node in nodes.items():
        if node.type == TYPE_STREAM:
            start, size = meta[i][3], meta[i][4]
            node.data = read_mini(start, size) if size < cutoff else read_chain(start, size)
            if len(node.data) != size:
                raise CfbError("stream %r is truncated" % node.path)
    layout = Layout(n_sectors, dir_start, mf_start, n_mf, difat_start, n_difat, fat_sectors, difat_sectors, fat, mfat, slots)
    return Cfb(hdr, root, layout, len(buf))


# ----------------------------------------------------------------------------- writer


def _chain(fat: list[int], start: int) -> list[int]:
    out: list[int] = []
    seen = set()
    while start <= MAXREG:
        if start in seen or start >= len(fat):
            raise CfbError("corrupt chain in layout")
        seen.add(start)
        out.append(start)
        start = fat[start]
    return out


def _entry_bytes(node: Node, slot: Slot, size: int) -> bytes:
    nm = node.name.encode("utf-16-le", "surrogatepass")
    if len(nm) > 62:
        raise CfbError("name too long: %r" % node.name)
    e = bytearray(128)
    e[: len(nm)] = nm
    struct.pack_into("<H", e, 64, len(nm) + 2)
    e[66] = node.type
    e[67] = slot.color
    struct.pack_into("<III", e, 68, slot.left, slot.right, slot.child)
    e[80:96] = node.clsid
    struct.pack_into("<IQQIQ", e, 96, node.state_bits, node.created, node.modified, slot.start, size)
    return bytes(e)


def _stream_size(node: Node, slot: Slot) -> int:
    return len(node.data) if node.type == TYPE_STREAM else slot.size


def layout_matches(root: Node, layout: Layout, cutoff: int) -> bool:
    """True when `layout` can host exactly the entries and stream sizes of `root`."""
    nodes = list(walk(root))
    by_path = {s.path: s for s in layout.slots if s.path is not None}
    if len(by_path) != len(nodes) or any(n.path not in by_path for n in nodes):
        return False
    try:
        for n in nodes:
            if n.type != TYPE_STREAM or not n.data:
                continue
            s = by_path[n.path]
            size = len(n.data)
            if size >= cutoff:
                if len(_chain(layout.fat, s.start)) != -(-size // SECTOR):
                    return False
            elif len(_chain(layout.mfat, s.start)) != -(-size // MINI):
                return False
    except (CfbError, IndexError):
        return False
    return True


def assemble(header: Header, root: Node, layout: Layout) -> bytes:
    nodes = list(walk(root))
    by_path = {s.path: s for s in layout.slots if s.path is not None}
    fat = layout.fat
    buf = bytearray(SECTOR * (layout.sector_count + 1))

    buf[0:8] = MAGIC
    buf[8:24] = header.clsid
    struct.pack_into("<HHHHH", buf, 0x18, header.minor, header.major, header.byte_order, header.sector_shift, header.mini_shift)
    buf[0x22:0x28] = header.reserved
    struct.pack_into(
        "<IIIIIIIII",
        buf,
        0x28,
        header.num_dir_sectors,
        len(layout.fat_sectors),
        layout.dir_start,
        header.transaction_sig,
        header.mini_cutoff,
        layout.mfat_start,
        layout.n_mfat,
        layout.difat_start,
        layout.n_difat,
    )
    head = list(layout.fat_sectors[:109])
    head += [FREESECT] * (109 - len(head))
    struct.pack_into("<109I", buf, 0x4C, *head)

    def put(sec: int, data: bytes) -> None:
        off = (sec + 1) * SECTOR
        if off + len(data) > len(buf):
            raise CfbError("layout sector out of range")
        buf[off : off + len(data)] = data

    rest = layout.fat_sectors[109:]
    for k, ds in enumerate(layout.difat_sectors):
        part = rest[k * 127 : (k + 1) * 127]
        part = part + [FREESECT] * (127 - len(part))
        nxt = layout.difat_sectors[k + 1] if k + 1 < len(layout.difat_sectors) else ENDOFCHAIN
        put(ds, struct.pack("<128I", *part, nxt))
    for k, fs in enumerate(layout.fat_sectors):
        put(fs, struct.pack("<128I", *fat[k * 128 : (k + 1) * 128]))

    dir_chain = _chain(fat, layout.dir_start)
    if len(dir_chain) * 4 != len(layout.slots):
        raise CfbError("directory size does not match layout")
    node_by_path = {n.path: n for n in nodes}
    dbytes = bytearray()
    for s in layout.slots:
        if s.path is None:
            dbytes += s.raw
        else:
            n = node_by_path[s.path]
            dbytes += _entry_bytes(n, s, _stream_size(n, s))
    for k, sec in enumerate(dir_chain):
        put(sec, bytes(dbytes[k * SECTOR : (k + 1) * SECTOR]))

    root_slot = by_path[""]
    mini = bytearray(root_slot.size)
    for n in nodes:
        if n.type != TYPE_STREAM or not n.data:
            continue
        s = by_path[n.path]
        data = n.data
        if len(data) >= header.mini_cutoff:
            for k, sec in enumerate(_chain(fat, s.start)):
                put(sec, data[k * SECTOR : (k + 1) * SECTOR])
        else:
            for k, ms in enumerate(_chain(layout.mfat, s.start)):
                if (ms + 1) * MINI > len(mini):
                    raise CfbError("mini stream too small for layout")
                mini[ms * MINI : (ms + 1) * MINI] = data[k * MINI : (k + 1) * MINI].ljust(MINI, b"\0")
    if root_slot.start <= MAXREG:
        for k, sec in enumerate(_chain(fat, root_slot.start)):
            put(sec, bytes(mini[k * SECTOR : (k + 1) * SECTOR]))
    if layout.mfat_start <= MAXREG:
        mf = struct.pack("<%dI" % len(layout.mfat), *layout.mfat)
        for k, sec in enumerate(_chain(fat, layout.mfat_start)):
            put(sec, mf[k * SECTOR : (k + 1) * SECTOR])
    for off, data in layout.patches:
        buf[off : off + len(data)] = data
    return bytes(buf)


def _build_tree(slots: dict[str, Slot], parent: Node, parent_slot: Slot) -> None:
    kids = parent.children

    def rec(lo: int, hi: int, depth: int, maxd: int, perfect: bool) -> int:
        if lo >= hi:
            return NOSTREAM
        mid = (lo + hi) // 2
        s = slots[kids[mid].path]
        s.color = 1 if (depth == maxd and not perfect) else 0
        s.left = rec(lo, mid, depth + 1, maxd, perfect)
        s.right = rec(mid + 1, hi, depth + 1, maxd, perfect)
        return s.index

    n = len(kids)
    if n:
        maxd = n.bit_length() - 1
        perfect = n == (1 << (maxd + 1)) - 1
        parent_slot.child = rec(0, n, 0, maxd, perfect)
    for k in kids:
        if k.type == TYPE_STORAGE:
            _build_tree(slots, k, slots[k.path])


def canonical_layout(header: Header, root: Node) -> Layout:
    """A tidy sequential layout, used when no usable original layout exists."""

    def sort_tree(n: Node) -> None:
        n.children.sort(key=lambda c: sort_key(c.name))
        for c in n.children:
            sort_tree(c)

    sort_tree(root)
    nodes = list(walk(root))
    slots = {n.path: Slot(i, n.path) for i, n in enumerate(nodes)}
    _build_tree(slots, root, slots[""])
    slot_list = [slots[n.path] for n in nodes]
    while len(slot_list) % 4:
        unused = bytearray(128)
        struct.pack_into("<III", unused, 68, NOSTREAM, NOSTREAM, NOSTREAM)
        slot_list.append(Slot(len(slot_list), None, raw=bytes(unused)))

    cutoff = header.mini_cutoff
    mini_total = 0
    for n in nodes:
        if n.type == TYPE_STREAM and 0 < len(n.data) < cutoff:
            mini_total += -(-len(n.data) // MINI)
    n_dir = len(slot_list) // 4
    n_mfat = -(-mini_total // 128)
    mini_secs = -(-(mini_total * MINI) // SECTOR)
    big_secs = sum(-(-len(n.data) // SECTOR) for n in nodes if n.type == TYPE_STREAM and len(n.data) >= cutoff)
    body = n_dir + n_mfat + mini_secs + big_secs
    n_fat = n_difat = 0
    while True:
        total = body + n_fat + n_difat
        want_fat = -(-total // 128)
        want_difat = -(-(max(want_fat - 109, 0)) // 127)
        if (want_fat, want_difat) == (n_fat, n_difat):
            break
        n_fat, n_difat = want_fat, want_difat
    fat = [FREESECT] * (n_fat * 128)

    pos = 0

    def alloc(count: int) -> int:
        nonlocal pos
        if count == 0:
            return ENDOFCHAIN
        start = pos
        for k in range(count):
            fat[start + k] = start + k + 1 if k + 1 < count else ENDOFCHAIN
        pos += count
        return start

    dir_start = alloc(n_dir)
    mfat_start = alloc(n_mfat)
    root_slot = slots[""]
    root_slot.start = alloc(mini_secs)
    root_slot.size = mini_total * MINI
    mfat = [FREESECT] * (n_mfat * 128)
    mpos = 0
    for n in nodes:
        s = slots[n.path]
        if n.type == TYPE_STREAM:
            size = len(n.data)
            if size == 0:
                s.start = ENDOFCHAIN
            elif size < cutoff:
                cnt = -(-size // MINI)
                s.start = mpos
                for k in range(cnt):
                    mfat[mpos + k] = mpos + k + 1 if k + 1 < cnt else ENDOFCHAIN
                mpos += cnt
            else:
                s.start = alloc(-(-size // SECTOR))
        elif n.type == TYPE_STORAGE:
            s.start = 0
    fat_sectors = list(range(pos, pos + n_fat))
    for f in fat_sectors:
        fat[f] = FATSECT
    pos += n_fat
    difat_sectors = list(range(pos, pos + n_difat))
    for d in difat_sectors:
        fat[d] = DIFSECT
    pos += n_difat
    return Layout(
        pos,
        dir_start,
        mfat_start,
        n_mfat,
        difat_sectors[0] if difat_sectors else ENDOFCHAIN,
        n_difat,
        fat_sectors,
        difat_sectors,
        fat,
        mfat,
        slot_list,
    )


def diff_patches(built: bytes, original: bytes) -> list[tuple[int, bytes]]:
    """Byte ranges where `original` differs from `built` (same length required)."""
    if len(built) != len(original):
        raise CfbError("rebuilt size differs from original")
    patches: list[tuple[int, bytes]] = []
    step = 4096
    for off in range(0, len(original), step):
        if built[off : off + step] == original[off : off + step]:
            continue
        end = min(off + step, len(original))
        i = off
        while i < end:
            if built[i] == original[i]:
                i += 1
                continue
            last = i
            gap = 0
            k = i
            while k < end and gap < 8:
                if built[k] != original[k]:
                    last = k
                    gap = 0
                else:
                    gap += 1
                k += 1
            patches.append((i, bytes(original[i : last + 1])))
            i = last + 1
    return patches
