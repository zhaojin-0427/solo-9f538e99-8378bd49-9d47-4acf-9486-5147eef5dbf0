#!/usr/bin/env python3
"""Generate valid and invalid DTB v17 corpus blobs for the service tests.

Run with:  python3 -m tests.make_corpus [output_dir]

Outputs:
  <out>/good/minimal.dtb            small valid blob (with NOPs + waste strings)
  <out>/bad/<reason>.dtb            one deliberately malformed blob per reason
  <out>/large/base-20k.dtb          20k-node base board
  <out>/large/manifest.json         expected node/property counts
"""

from __future__ import annotations

import json
import os
import struct
import sys

MAGIC = 0xD00DFEED
VERSION = 17
BEGIN_NODE, END_NODE, PROP, NOP, END = 1, 2, 3, 4, 9
HEADER_SIZE = 40


# --------------------------------------------------------------------------
# Low level blob builder (allows deliberate malformed output)
# --------------------------------------------------------------------------


class BlobBuilder:
    def __init__(self):
        self.strings = bytearray()
        self.string_off = {}
        self.struct = bytearray()
        self.memrsv = bytearray()
        self.allow_nop = True

    def add_string(self, s: bytes) -> int:
        if s in self.string_off:
            return self.string_off[s]
        off = len(self.strings)
        self.string_off[s] = off
        self.strings.extend(s)
        self.strings.append(0)
        return off

    def add_waste(self, s: bytes) -> int:
        """Add a string that no property references (must be canonicalized away)."""
        off = len(self.strings)
        self.strings.extend(s)
        self.strings.append(0)
        return off

    def nop(self):
        if self.allow_nop:
            self.struct.extend(struct.pack(">I", NOP))

    def begin(self, name: bytes):
        self.struct.extend(struct.pack(">I", BEGIN_NODE))
        self.struct.extend(name)
        self.struct.append(0)
        while len(self.struct) % 4:
            self.struct.append(0)

    def end_node(self):
        self.struct.extend(struct.pack(">I", END_NODE))

    def prop(self, name: bytes, value: bytes, name_off=None):
        off = self.add_string(name) if name_off is None else name_off
        self.struct.extend(struct.pack(">III", PROP, len(value), off))
        self.struct.extend(value)
        while len(self.struct) % 4:
            self.struct.append(0)

    def raw_u32(self, value: int):
        self.struct.extend(struct.pack(">I", value))

    def raw_bytes(self, data: bytes):
        self.struct.extend(data)

    def reserve(self, addr: int, size: int):
        self.memrsv.extend(struct.pack(">QQ", addr, size))

    def finalize(self, *, magic=MAGIC, version=VERSION,
                 struct_override=None, strings_override=None,
                 header_delta=None, size_delta=0,
                 off_struct_delta=0, off_strings_delta=0,
                 size_struct_delta=0, size_strings_delta=0,
                 off_rsv_override=None):
        rsv = bytearray(self.memrsv)
        rsv.extend(struct.pack(">QQ", 0, 0))
        while len(rsv) % 8:
            rsv.append(0)
        struct_blob = self.struct if struct_override is None else struct_override
        strings_blob = self.strings if strings_override is None else strings_override
        # a valid strings block always ends in NUL and is non-empty
        if strings_override is None and not strings_blob:
            strings_blob = b"\x00"
        off_rsv = HEADER_SIZE if off_rsv_override is None else off_rsv_override
        off_struct = off_rsv + len(rsv) + off_struct_delta
        off_strings = off_struct + len(struct_blob) + off_strings_delta
        total = (off_rsv + len(rsv) + len(struct_blob) + len(strings_blob)
                 + size_delta)
        size_struct = len(struct_blob) + size_struct_delta
        size_strings = len(strings_blob) + size_strings_delta
        header = struct.pack(
            ">10I", magic, total, off_struct, off_strings, off_rsv,
            version, 16, 0, size_strings, size_struct)
        if header_delta:
            header = bytearray(header)
            for off, val in header_delta.items():
                header[off:off + 4] = struct.pack(">I", val)
            header = bytes(header)
        gap1 = b"\x00" * (off_struct - off_rsv - len(rsv))
        gap2 = b"\x00" * (off_strings - off_struct - len(struct_blob))
        return (header + rsv + gap1 + struct_blob + gap2 + strings_blob)


# --------------------------------------------------------------------------
# Good reference tree
# --------------------------------------------------------------------------


def good_blob():
    b = BlobBuilder()
    b.reserve(0x1000, 0x2000)
    b.add_waste(b"unused,waste-property")
    b.add_waste(b"dead,string")
    b.nop()
    b.begin(b"")                       # root
    b.nop()
    b.prop(b"compatible", b"acme,board\x00")
    b.prop(b"phandle", struct.pack(">I", 0x100))
    b.begin(b"cpus")
    b.begin(b"cpu@0")
    b.prop(b"reg", struct.pack(">I", 0))
    b.prop(b"status", b"okay\x00")
    b.end_node()
    b.begin(b"cpu@1")
    b.prop(b"reg", struct.pack(">I", 1))
    b.prop(b"status", b"disabled\x00")
    b.end_node()
    b.end_node()                        # /cpus
    b.begin(b"soc@fe000000")
    b.begin(b"serial@1000")
    b.prop(b"compatible", b"acme,uart\x00")
    b.prop(b"phandle", struct.pack(">I", 0x200))
    b.end_node()
    b.begin(b"serial@2000")
    b.prop(b"phandle", struct.pack(">I", 0x201))
    b.prop(b"interrupt-parent", struct.pack(">I", 0x100))
    b.end_node()
    b.end_node()                        # /soc
    b.nop()
    b.end_node()                        # root
    b.nop()
    b.raw_u32(END)
    return b.finalize()


def _good_builder() -> BlobBuilder:
    b = BlobBuilder()
    b.begin(b"")
    b.prop(b"compatible", b"acme,x\x00")
    b.prop(b"phandle", struct.pack(">I", 0x10))
    b.begin(b"child"); b.prop(b"reg", struct.pack(">I", 1)); b.end_node()
    b.end_node()
    b.raw_u32(END)
    return b


# --------------------------------------------------------------------------
# Bad corpus: one mutation per required rejection reason
# --------------------------------------------------------------------------


def bad_corpus():
    out = {}

    # bad_magic
    out["bad_magic"] = _good_builder().finalize(magic=0xDEADBEEF)
    # bad_version
    out["bad_version"] = _good_builder().finalize(version=16)
    # truncated_blob: valid header, but fewer bytes delivered than totalsize
    full = _good_builder().finalize()
    claimed = struct.unpack(">I", full[4:8])[0]
    out["truncated_blob"] = full[:claimed - 16]
    # trailing_bytes: header totalsize smaller than the delivered blob
    out["trailing_bytes"] = (full[:4]
                             + struct.pack(">I", claimed - 8) + full[8:])
    # region_out_of_bounds: struct size extends past totalsize
    out["region_out_of_bounds"] = _good_builder().finalize(size_struct_delta=128)
    # region_overlap: strings offset pulled into the struct block
    out["region_overlap"] = _good_builder().finalize(off_strings_delta=-16)
    # misaligned_region: strings offset forced to a non 4-byte boundary
    sb = _good_builder()
    off_strings = struct.unpack(">I", sb.finalize()[12:16])[0]
    out["misaligned_region"] = sb.finalize(header_delta={12: off_strings + 1})
    # bad_token: unknown token right after the root begins
    sb = BlobBuilder()
    sb.begin(b""); sb.raw_u32(0x77777777)
    out["bad_token"] = sb.finalize()
    # unclosed_node: root opened, never closed, then FDT_END
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"compatible", b"x\x00"); sb.raw_u32(END)
    out["unclosed_node"] = sb.finalize()
    # unmatched_end_node: extra END_NODE with an empty stack
    sb = BlobBuilder()
    sb.begin(b""); sb.end_node(); sb.raw_u32(END_NODE); sb.raw_u32(END)
    out["unmatched_end_node"] = sb.finalize()
    # property_after_child
    sb = BlobBuilder()
    sb.begin(b"")
    sb.begin(b"child"); sb.end_node()
    sb.prop(b"late-prop", b"v\x00")
    sb.raw_u32(END)
    out["property_after_child"] = sb.finalize()
    # depth_exceeded: root + 32 nested levels => depth 33 when the last opens
    sb = BlobBuilder()
    sb.begin(b"")
    for i in range(32):
        sb.begin(("l%d" % i).encode())
    for i in range(32):
        sb.end_node()
    sb.end_node(); sb.raw_u32(END)
    out["depth_exceeded"] = sb.finalize()
    # duplicate_node
    sb = BlobBuilder()
    sb.begin(b""); sb.begin(b"dup"); sb.end_node()
    sb.begin(b"dup"); sb.end_node(); sb.end_node(); sb.raw_u32(END)
    out["duplicate_node"] = sb.finalize()
    # duplicate_property
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"p", b"a\x00"); sb.prop(b"p", b"b\x00")
    sb.end_node(); sb.raw_u32(END)
    out["duplicate_property"] = sb.finalize()
    # strings_not_terminated: strings block ending without NUL
    sb = _good_builder()
    bad_strings = bytes(sb.strings).rstrip(b"\x00")
    out["strings_not_terminated"] = sb.finalize(
        strings_override=bad_strings,
        size_strings_delta=-(len(sb.strings) - len(bad_strings)))
    # bad_string_offset: property name offset beyond the strings block
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"x", b"1\x00", name_off=999999)
    sb.end_node(); sb.raw_u32(END)
    out["bad_string_offset"] = sb.finalize()
    # bad_phandle_width: 3-byte phandle inside an otherwise valid node
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"phandle", b"\x00\x01\x00")
    sb.end_node(); sb.raw_u32(END)
    out["bad_phandle_width"] = sb.finalize()
    # bad_phandle_value zero
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"phandle", struct.pack(">I", 0))
    sb.end_node(); sb.raw_u32(END)
    out["bad_phandle_zero"] = sb.finalize()
    # bad_phandle_value all-ones
    sb = BlobBuilder()
    sb.begin(b""); sb.prop(b"phandle", struct.pack(">I", 0xFFFFFFFF))
    sb.end_node(); sb.raw_u32(END)
    out["bad_phandle_allone"] = sb.finalize()
    # duplicate_phandle
    sb = BlobBuilder()
    sb.begin(b"")
    sb.begin(b"a"); sb.prop(b"phandle", struct.pack(">I", 0x55)); sb.end_node()
    sb.begin(b"b"); sb.prop(b"phandle", struct.pack(">I", 0x55)); sb.end_node()
    sb.end_node(); sb.raw_u32(END)
    out["duplicate_phandle"] = sb.finalize()
    # bad_struct_padding: non-zero padding after a 1-byte property value
    sb = BlobBuilder()
    name_off = sb.add_string(b"p")
    custom = bytearray()
    custom.extend(struct.pack(">I", BEGIN_NODE))
    custom.append(0)                       # empty root name + NUL
    custom.extend(b"\x00\x00\x00")        # aligned
    custom.extend(struct.pack(">III", PROP, 1, name_off))
    custom.extend(b"Q")                    # 1-byte value
    custom.extend(b"\x01\x02\x03")        # non-zero padding
    custom.extend(struct.pack(">I", END_NODE))
    custom.extend(struct.pack(">I", END))
    out["bad_struct_padding"] = sb.finalize(struct_override=bytes(custom))
    # node_name_unterminated: node name runs to the end of the struct block
    sb = BlobBuilder()
    sb.raw_u32(BEGIN_NODE)
    sb.raw_bytes(b"abcdefgh" * 8)   # no NUL, ends exactly at boundary
    out["node_name_unterminated"] = sb.finalize()
    # missing_end: well-formed nodes but no FDT_END token, only trailing NOPs
    sb = BlobBuilder()
    sb.begin(b""); sb.end_node(); sb.nop(); sb.nop()
    out["missing_end"] = sb.finalize()
    # truncated_memrsv: declared struct start cuts the memrsv terminator in two
    sb = _good_builder()
    sb.reserve(0x1000, 0x2000)
    out["truncated_memrsv"] = sb.finalize(
        header_delta={8: HEADER_SIZE + 8})   # off_dt_struct inside terminator
    return out


# --------------------------------------------------------------------------
# 20k-node base board
# --------------------------------------------------------------------------


def large_blob(limit=20000):
    b = BlobBuilder()
    b.add_waste(b"waste,unused-0")
    b.nop()
    b.begin(b"")
    b.prop(b"compatible", b"acme,large-base\x00")
    b.prop(b"phandle", struct.pack(">I", 1))
    b.begin(b"buses")
    count = 1
    ph = 100
    bus_idx = 0
    while count < limit:
        bus_idx += 1
        b.begin(("bus@%x" % bus_idx).encode())
        b.prop(b"phandle", struct.pack(">I", ph)); ph += 1; count += 1
        b.prop(b"interrupt-parent", struct.pack(">I", 1))
        for leaf in range(4):
            if count >= limit:
                break
            nm = ("dev@%x" % ((bus_idx << 8) | leaf)).encode()
            b.begin(nm)
            b.prop(b"phandle", struct.pack(">I", ph)); ph += 1; count += 1
            b.prop(b"reg", struct.pack(">II", bus_idx, leaf))
            b.prop(b"interrupt-parent", struct.pack(">I", 1))
            if leaf % 7 == 0:
                b.prop(b"status", b"disabled\x00")
            else:
                b.prop(b"status", b"okay\x00")
            b.end_node()
        b.end_node()
    b.end_node()       # /buses
    b.end_node()       # root
    b.nop()
    b.raw_u32(END)
    blob = b.finalize()
    return blob, {"nodes": count, "phandles": ph - 1}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "tests/corpus"
    os.makedirs(os.path.join(out, "good"), exist_ok=True)
    os.makedirs(os.path.join(out, "bad"), exist_ok=True)
    os.makedirs(os.path.join(out, "large"), exist_ok=True)

    good = good_blob()
    with open(os.path.join(out, "good", "minimal.dtb"), "wb") as fh:
        fh.write(good)

    for reason, blob in sorted(bad_corpus().items()):
        with open(os.path.join(out, "bad", reason + ".dtb"), "wb") as fh:
            fh.write(blob)

    blob, meta = large_blob()
    with open(os.path.join(out, "large", "base-20k.dtb"), "wb") as fh:
        fh.write(blob)
    meta["blob_size"] = len(blob)
    with open(os.path.join(out, "large", "manifest.json"), "w") as fh:
        json.dump(meta, fh, indent=2)

    print("good: %d bytes" % len(good))
    print("bad corpus: %d files" % len(bad_corpus()))
    print("large: %d bytes, %s" % (len(blob), meta))


if __name__ == "__main__":
    main()
