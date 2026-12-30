#!/usr/bin/env python3
"""
eldoLED TOOLbox pro — Linux read/write tool.

Talks directly to the TOOLbox dongle (VID 04d8 PID ff00) via libusb-1.0.
No Wine, no FluxTool, no ft_server.

Read:  Standard RDM SET (0x20, PDL=0) for identity PIDs
       0xD0 extended register read for config parameters
Write: 0xD0 extended register write (opcode 0x0E)
       Changes the stored register value. May need a driver power cycle
       to take effect on the running DMX output.
DMX:   Chunked 0x13 frames, same path as FluxTool dmx.send.
       Levels hold only while frames are refreshed. When they stop,
       the driver falls back to its fail mode.

Usage:
    python3 eldotool2.py --help
    python3 eldotool2.py                    # Read all parameters
    python3 eldotool2.py --read             # Read only (safe, no writes)
    python3 eldotool2.py --write dmx_start_address 37
    python3 eldotool2.py --save-profile "Sunco 4in"
    python3 eldotool2.py --batch --start 37 --count 6 --profile "Sunco 4in"
    python3 eldotool2.py --batch --start 37 --count 6 --profile "Sunco 4in" --dry-run
    python3 eldotool2.py --dmx 1=128,2=64 --seconds 4
    python3 eldotool2.py --interactive      # Interactive menu
    python3 eldotool2.py --debug            # Verbose packet logging

Start-address writes are read-modify-write on packed registers 0x0001 and
0x0002. They keep fail mode and network resolution, then read back. A write
is refused if RDM discovery fails. Addresses are 1-255 in these registers
(1-512 DMX range is still checked against the live footprint).
"""
import ctypes
import ctypes.util
import struct
import sys
import time
import os
import argparse
import csv
import json
import re
from pathlib import Path

# ─── Rich dark theme ──────────────────────────────────────────────────
try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.prompt import Prompt, Confirm
    from rich.text import Text
    from rich.theme import Theme

    dark_theme = Theme({
        "header": "bold cyan",
        "label": "bold white",
        "value": "green",
        "warn": "bold yellow",
        "error": "bold red",
        "ok": "bold green",
        "dim": "dim",
        "param": "cyan",
        "addr": "dim yellow",
    })
    console = Console(theme=dark_theme, force_terminal=True)
except ImportError:
    console = None

# ─── libusb ───────────────────────────────────────────────────────────
libusb = ctypes.CDLL(ctypes.util.find_library("usb-1.0") or "libusb-1.0")
libusb.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
libusb.libusb_init.restype = ctypes.c_int
libusb.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
libusb.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
libusb.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
libusb.libusb_close.argtypes = [ctypes.c_void_p]
libusb.libusb_exit.argtypes = [ctypes.c_void_p]
libusb.libusb_bulk_transfer.argtypes = [ctypes.c_void_p, ctypes.c_uint8, ctypes.c_char_p,
                                        ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_uint]
libusb.libusb_bulk_transfer.restype = ctypes.c_int

VID, PID = 0x04D8, 0xFF00
EP_OUT, EP_IN = 0x01, 0x81
BULK_SIZE = 64
TIMEOUT_MS = 2000
DRIVER_UID = bytes.fromhex('646f00136d74')
TOOLBOX_UID = bytes.fromhex('646f00000042')

PROGRAM_LOG = os.path.expanduser("~/eldotool-reads/program_log.csv")
PROGRAM_LOG_FIELDS = (
    "timestamp", "uid", "old_start", "new_start", "footprint", "resolution",
    "verify", "profile", "mismatches",
)
RESOLUTION_MAP = {0x30: "8-bit", 0x20: "16-bit"}
# Confirmed layout stores the start address in one byte (0x0002 lo, 0x0001 hi).
MAX_STORED_START = 255


def format_uid(uid):
    if not uid:
        return ""
    return f"{uid[:2].hex()}:{uid[2:].hex()}"


def resolution_label(vhi):
    return RESOLUTION_MAP.get(vhi, f"0x{vhi:02x}")


def device_info_fields(identity):
    """Return (footprint, rdm_start) from DEVICE_INFO, or (None, None)."""
    d = identity.get("DEVICE_INFO") if identity else None
    if not d or len(d) < 16:
        return None, None
    footprint = (d[10] << 8) | d[11]
    start = (d[14] << 8) | d[15]
    return footprint, start


def validate_start_address(start, footprint=None):
    """Return an error string, or None if the address may be programmed."""
    if type(start) is not int:
        return "Start address must be an integer"
    if start < 1 or start > 512:
        return f"Start address must be 1-512, got {start}"
    if start > MAX_STORED_START:
        return (
            f"Start address {start} is above 255. The 0xD0 start-address "
            "registers only store one byte (confirmed 1-255). Refusing."
        )
    if footprint is not None:
        if footprint < 1:
            return f"Invalid DMX footprint {footprint}"
        last = start + footprint - 1
        if last > 512:
            return (
                f"Start {start} with footprint {footprint} occupies channels "
                f"{start}-{last}, which exceeds 512"
            )
    return None


def append_program_log(uid, old_start, new_start, footprint, resolution, verify,
                       profile="", mismatches=""):
    path = PROGRAM_LOG
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new_file = (not os.path.exists(path)) or os.path.getsize(path) == 0
    fieldnames = list(PROGRAM_LOG_FIELDS)
    if not new_file:
        with open(path, "r", newline="") as f:
            header = next(csv.reader(f), [])
        if header:
            # Keep existing columns and append any new ones on future rows
            # by rewriting only if this is already the current schema; otherwise
            # write the new schema's extra keys when present in the header, and
            # fall back to the union starting with the file's header.
            fieldnames = list(header)
            for name in PROGRAM_LOG_FIELDS:
                if name not in fieldnames:
                    fieldnames.append(name)
    with open(path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        if new_file:
            writer.writeheader()
        writer.writerow({
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "uid": format_uid(uid) if isinstance(uid, (bytes, bytearray)) else str(uid or ""),
            "old_start": "" if old_start is None else old_start,
            "new_start": "" if new_start is None else new_start,
            "footprint": "" if footprint is None else footprint,
            "resolution": "" if resolution is None else resolution,
            "verify": verify,
            "profile": profile or "",
            "mismatches": mismatches or "",
        })
    return path



# ─── Parameter map (from d0-frame.md + FluxTool analysis) ─────────────
# Each entry: (name, d0_addr, description, value_map_or_None)
PARAM_MAP = [
    ("dmx_start_address", 0x0002, "Network start address", None),
    ("fail_mode", 0x0001, "Fail mode", {0x60: "Goto Scene 1", 0x20: "Retain last value"}),
    ("interpolation", 0x0037, "Interpolation", {0x00: "Off", 0x0C: "White"}),
    ("dimming_curve", 0x004F, "Dimming curve", {0x00: "Linear", 0x01: "Logarithmic"}),
    ("ntc_throttling_temp", 0x009D, "NTC throttling temperature", None),
    ("power_scaling", 0x00A7, "Power scaling", None),
    ("current_cs1", 0x00AA, "Output current channel 1", None),
    ("current_cs2", 0x00AB, "Output current channel 2", None),
    ("current_cs3", 0x00AC, "Output current channel 3", None),
    ("current_cs4", 0x00AD, "Output current channel 4", None),
    ("scene1_out12", 0x000A, "Scene 1 outputs 1 and 2", None),
    ("scene1_out34", 0x000B, "Scene 1 outputs 3 and 4", None),
    ("scene2_out12", 0x000C, "Scene 2 outputs 1 and 2", None),
    ("scene2_out34", 0x000D, "Scene 2 outputs 3 and 4", None),
    ("group4_scaling", 0x003F, "Group 4 scaling", {0x00: "Off", 0xFF: "On"}),
    ("group4_mapping", 0x0053, "Group 4 channel mapping", None),
    ("network_resolution", 0x0002, "Network resolution", {0x30: "8-bit", 0x20: "16-bit"}),
]

# FluxTool profile editor, from Windows screenshots of the Bench Test profile.
# options are the dropdown order. A byte is listed only when it was confirmed
# on hardware. Do not assign the other options a byte from their menu position.
FLUX_FIELDS = {
    "fail_mode": {
        "options": ["Retain last value", "Goto Scene 1", "Goto Scene 2"],
    },
    "interpolation": {
        "options": ["Off", "Video", "Colour", "White", "Glow"],
    },
    "dimming_curve": {
        "options": ["logarithmic", "linear", "linear soft-start", "square"],
    },
    "network_resolution": {
        "options": ["8 bit", "16 bit"],
    },
    "group4_scaling": {
        "options": ["Off", "On"],
    },
    "dmx_start_address": {"min": 1, "max": 512},
    "ntc_throttling_temp": {"min": 0, "max": 150, "unit": "°C"},
    "power_scaling": {"min": 0, "max": 255},
    "current_cs1": {"min": 150, "max": 1400, "unit": "mA"},
    "current_cs2": {"min": 150, "max": 1400, "unit": "mA"},
    "current_cs3": {"min": 150, "max": 1400, "unit": "mA"},
    "current_cs4": {"min": 150, "max": 1400, "unit": "mA"},
    "scene1_out12": {"min": 0, "max": 255, "note": "each output"},
    "scene1_out34": {"min": 0, "max": 255, "note": "each output"},
    "scene2_out12": {"min": 0, "max": 255, "note": "each output"},
    "scene2_out34": {"min": 0, "max": 255, "note": "each output"},
    "group4_mapping": {"min": 1, "max": 4, "note": "FluxTool shows 1-based; register low byte is 0-based"},
}

# Seen in FluxTool, not yet tied to a register we read.
FLUX_UNMAPPED = {
    "startup_mode": ["Goto Scene 1", "Goto Scene 2"],
    "network_channel_count": {"min": 1, "max": 4},
    "group_channel_mapping": {"min": 1, "max": 4},
    "max_aggregate_current": "3400 mA advised",
}

# PIDs for identity reads (SET with no data → driver returns current value)
IDENTITY_PIDS = [
    ('DEVICE_INFO', 0x0060),
    ('SENSOR_0', 0x0200),
    ('MODEL', 0x0080),
    ('MANUFACTURER', 0x0081),
    ('LABEL', 0x0082),
]

# Discovery frames (from captured FluxTool traffic)
DUB1 = bytes.fromhex('cc0118ffffffffffff00000000000000000000001000030006f2')
DUB2 = bytes.fromhex('cc0124ffffffffffff00000000000000000000001000010c000000000000ffffffffffff0d02')


# ─── USB helpers ──────────────────────────────────────────────────────
def bulk_write(handle, data, debug=False):
    buf = ctypes.create_string_buffer(BULK_SIZE)
    ctypes.memmove(buf, data, min(len(data), BULK_SIZE))
    xfer = ctypes.c_int(0)
    rc = libusb.libusb_bulk_transfer(handle, EP_OUT, buf, BULK_SIZE, ctypes.byref(xfer), TIMEOUT_MS)
    if debug:
        print(f"  OUT rc={rc} xfer={xfer.value} {' '.join(f'{b:02x}' for b in data[:24])}")
    if rc != 0:
        raise RuntimeError(f"bulk_write failed rc={rc}")


def bulk_read(handle, debug=False):
    buf = ctypes.create_string_buffer(BULK_SIZE)
    xfer = ctypes.c_int(0)
    rc = libusb.libusb_bulk_transfer(handle, EP_IN, buf, BULK_SIZE, ctypes.byref(xfer), TIMEOUT_MS)
    if debug:
        print(f"  IN  rc={rc} xfer={xfer.value}")
    if rc != 0:
        return None
    return bytes(buf.raw[:xfer.value])


def dmx_poll(handle, debug=False):
    pkt = bytearray(BULK_SIZE)
    pkt[0] = 0x14
    bulk_write(handle, bytes(pkt), debug)
    return bulk_read(handle, debug)


def reg_read(handle, reg, debug=False):
    pkt = bytearray(BULK_SIZE)
    pkt[0] = 0x0d
    pkt[2] = reg
    bulk_write(handle, bytes(pkt), debug)
    resp, rc = bulk_read(handle, debug), 0
    if resp is None:
        return None
    return (resp[3] << 8) | resp[4] if len(resp) >= 5 else None


# ─── RDM ──────────────────────────────────────────────────────────────
def rdm_send(handle, rdm_frame, sub_data=bytes.fromhex('0fa00400'), polls=5, debug=False):
    """Send RDM frame via 0x13, collect poll responses."""
    pkt = bytearray(BULK_SIZE)
    pkt[0] = 0x13
    pkt[1] = 0x80
    pkt[2] = 0x09
    for i, b in enumerate(sub_data[:4]):
        pkt[3 + i] = b
    pkt[7] = len(rdm_frame)
    for i, b in enumerate(rdm_frame):
        if 8 + i < BULK_SIZE:
            pkt[8 + i] = b
    bulk_write(handle, bytes(pkt), debug)
    echo = bulk_read(handle, debug)  # 0x93 echo
    responses = []
    for _ in range(polls):
        time.sleep(0.04)
        resp = dmx_poll(handle, debug)
        if resp and any(resp[4:40]):
            responses.append(resp)
    return responses


def parse_dmx_levels(spec):
    """Parse '1=128,2=64' into {channel: value}. Channels are 1-512."""
    levels = {}
    if not spec or not spec.strip():
        return levels
    for part in spec.split(','):
        part = part.strip()
        if not part:
            continue
        if '=' not in part:
            raise ValueError(f"expected CH=VAL, got {part!r}")
        ch_s, val_s = part.split('=', 1)
        ch = int(ch_s, 0)
        val = int(val_s, 0)
        if not 1 <= ch <= 512:
            raise ValueError(f"channel {ch} out of range 1-512")
        if not 0 <= val <= 255:
            raise ValueError(f"value {val} out of range 0-255")
        levels[ch] = val
    return levels


def build_protocol_packets(payload, break_byte=0, answer_timeout=0, flags=0):
    """Chunk a protocol payload the way ft_server's DMX send path does.

    First 0x13 packet carries up to 56 bytes at offset 8.
    Continuation 0x13 packets carry up to 60 bytes at offset 4.
    Byte 1 of the first packet is (continuation count | 0x80).
    This is the wire format behind FluxTool dmx.send. Break byte 0
    matches captured frames when break_time is left at the default.
    """
    payload = bytes(payload)
    n = len(payload)
    if n > 600:
        raise ValueError(f"payload {n} bytes is longer than the chunker allows")
    if n <= 0x38:
        first_len = n
        n_cont = 0
    else:
        first_len = 0x38
        n_cont = (n - 0x38) // 0x3c + 1
    packets = []
    first = bytearray(BULK_SIZE)
    first[0] = 0x13
    first[1] = (n_cont | 0x80) & 0xFF
    first[2] = break_byte & 0xFF
    first[3] = (answer_timeout >> 8) & 0xFF
    first[4] = answer_timeout & 0xFF
    first[5] = flags & 0xFF
    first[6] = 0
    first[7] = first_len
    first[8:8 + first_len] = payload[:first_len]
    packets.append(bytes(first))
    offset = first_len
    for i in range(n_cont):
        chunk = payload[offset:offset + 0x3c]
        offset += len(chunk)
        cont = bytearray(BULK_SIZE)
        cont[0] = 0x13
        cont[1] = i + 1
        cont[2] = 0
        cont[3] = len(chunk)
        cont[4:4 + len(chunk)] = chunk
        packets.append(bytes(cont))
    return packets


def send_protocol(handle, payload, debug=False, break_byte=0, flags=0):
    """Send one protocol payload. Returns the 0x93 echo of each chunk."""
    echoes = []
    for pkt in build_protocol_packets(payload, break_byte=break_byte, flags=flags):
        bulk_write(handle, pkt, debug)
        echoes.append(bulk_read(handle, debug))
    return echoes


def send_dmx_levels(handle, levels, seconds=3.0, start_code=0, debug=False, hz=25):
    """Stream a DMX frame for `seconds`. levels is {channel: 0-255}.

    Channel 1 is byte 1. Byte 0 is the start code (0x00 for normal DMX).
    The dongle only holds the level while frames keep coming.
    """
    frame = bytearray(513)
    frame[0] = start_code & 0xFF
    for ch, val in levels.items():
        frame[ch] = val & 0xFF
    period = 1.0 / hz if hz else 0.04
    deadline = time.time() + max(0.0, seconds)
    sent = 0
    first_echo = None
    while True:
        echoes = send_protocol(handle, frame, debug=(debug and sent == 0))
        if first_echo is None:
            first_echo = echoes[0] if echoes else None
        sent += 1
        now = time.time()
        if now >= deadline:
            break
        time.sleep(min(period, deadline - now))
    return sent, first_echo, bytes(frame)


def build_rdm(dest, src, cmd_class, pid, data=b''):
    """Build an E1.20 RDM frame."""
    pdl = len(data)
    ml = 24 + pdl
    frame = bytearray(ml + 2)
    frame[0] = 0xCC
    frame[1] = 0x01
    frame[2] = ml
    frame[3:9] = dest
    frame[9:15] = src
    frame[15] = 0x00  # PORT_ID
    frame[16] = 0x00  # MESSAGE_COUNT
    frame[20] = cmd_class
    frame[21] = (pid >> 8) & 0xFF
    frame[22] = pid & 0xFF
    frame[23] = pdl
    frame[24:24 + pdl] = data
    csum = sum(frame[:ml]) & 0xFFFF
    frame[ml] = (csum >> 8) & 0xFF
    frame[ml + 1] = csum & 0xFF
    return bytes(frame)


def find_set_response(responses, expected_pid=None):
    """Find 0x21 SET response in poll data."""
    for resp in responses:
        data = resp[4:48]
        for i in range(len(data) - 4):
            if data[i] == 0x21:
                pid = (data[i + 1] << 8) | data[i + 2]
                pdl = data[i + 3]
                if pdl < 32 and i + 4 + pdl <= len(data):
                    if expected_pid is None or pid == expected_pid:
                        return {'pid': pid, 'pdl': pdl, 'data': bytes(data[i + 4:i + 4 + pdl])}
    return None


def decode_discovery(pkt):
    """Decode an RDM DISC_UNIQUE_BRANCH reply: preamble 0xFE, 0xAA separator,
    12 encoded UID bytes (a&b pairs), 4 encoded checksum bytes. Any manufacturer
    ID is accepted (e.g. Acuity-branded drivers report 026f)."""
    if not pkt:
        return None
    pkt = bytes(pkt)
    for i in range(len(pkt) - 16):
        if pkt[i] != 0xAA or (i > 0 and pkt[i - 1] not in (0xFE, 0xAA)):
            continue
        enc = pkt[i + 1:i + 17]
        if len(enc) < 16:
            continue
        uid = bytes(enc[j] & enc[j + 1] for j in range(0, 12, 2))
        csum = bytes(enc[j] & enc[j + 1] for j in range(12, 16, 2))
        if (sum(enc[:12]) & 0xFFFF) != int.from_bytes(csum, 'big'):
            continue
        return uid, csum
    return None


# ─── 0xD0 extended register read/write ────────────────────────────────
def build_d0_frame(opcode, addr, val_lo=0, val_hi=0):
    """Build a 0xD0 extended register frame (9 bytes, inside 0x13 packet).
    Read:  opcode=0x0D   Write: opcode=0x0E
    Checksum = low byte of sum of first 8 bytes."""
    frame = bytearray(9)
    frame[0] = 0xD0
    frame[1] = opcode
    frame[4] = addr & 0xFF        # ADDR_LO
    frame[5] = (addr >> 8) & 0xFF  # ADDR_HI
    frame[6] = val_lo             # VAL_LO
    frame[7] = val_hi             # VAL_HI
    frame[8] = sum(frame[:8]) & 0xFF
    return bytes(frame)


def d0_read(handle, addr, debug=False):
    """Read a 0xD0 extended register. Returns (val_lo, val_hi) or None."""
    frame = build_d0_frame(0x0D, addr)
    responses = rdm_send(handle, frame, polls=4, debug=debug)
    for resp in responses:
        data = resp[4:48]
        for i in range(len(data) - 8):
            if data[i] == 0xD0 and data[i + 1] == 0x8D:
                addr_lo = data[i + 4]
                addr_hi = data[i + 5]
                val_lo = data[i + 6]
                val_hi = data[i + 7]
                if (addr_hi << 8 | addr_lo) == addr:
                    return val_lo, val_hi
    return None


def d0_write(handle, addr, val_lo, val_hi=0, debug=False):
    """Write a 0xD0 extended register. Returns True if write ACK received."""
    frame = build_d0_frame(0x0E, addr, val_lo, val_hi)
    responses = rdm_send(handle, frame, polls=6, debug=debug)
    for resp in responses:
        data = resp[4:48]
        for i in range(len(data) - 8):
            if data[i] == 0xD0 and data[i + 1] == 0x8E:
                addr_lo = data[i + 4]
                addr_hi = data[i + 5]
                resp_lo = data[i + 6]
                if (addr_hi << 8 | addr_lo) == addr and resp_lo == val_lo:
                    return True
    return False


# ─── High-level parameter operations ────────────────────────────────
def discover_driver(handle, debug=False, fallback=True):
    """Run RDM discovery and return the driver UID, or None.

    If discovery fails and fallback is True, return the original bench UID.
    That is only a last resort for reads. Writes must pass fallback=False.
    """
    for _attempt in range(3):
        rdm_send(handle, DUB1, bytes(4), polls=1, debug=debug)
        polls = rdm_send(handle, DUB2, bytes.fromhex('0fa00400'), polls=3, debug=debug)
        pkts = [bytes(p) for p in polls if p]
        candidates = list(pkts)
        # A reply can be split across two USB reports; join them without the
        # second report's 4-byte header.
        for a, b in zip(pkts, pkts[1:]):
            candidates.append(a + b[4:])
        for pkt in candidates:
            found = decode_discovery(pkt)
            if found:
                uid, csum = found
                return uid
    if fallback:
        return DRIVER_UID
    return None


def read_identity(handle, uid, debug=False):
    """Read identity parameters via standard RDM SET (0x20, PDL=0)."""
    results = {}

    def retarget(frame, dest):
        f = bytearray(frame)
        f[3:9] = dest
        ml = f[2]
        csum = sum(f[:ml]) & 0xFFFF
        f[ml] = (csum >> 8) & 0xFF
        f[ml + 1] = csum & 0xFF
        return bytes(f)

    for name, pid in IDENTITY_PIDS:
        frame = build_rdm(uid, TOOLBOX_UID, 0x20, pid)
        responses = rdm_send(handle, frame, polls=4, debug=debug)
        result = find_set_response(responses, pid)
        if result:
            results[name] = result['data']

    return results


def read_all_params(handle, debug=False):
    """Read all parameters: identity + 0xD0 extended registers."""
    # Discovery
    uid = discover_driver(handle, debug, fallback=False)
    if uid is None:
        uid = DRIVER_UID
        msg = (
            f"RDM discovery failed. Identity reads will use the stored bench "
            f"UID {format_uid(uid)}. Do not write."
        )
        if console:
            console.print(f"[warn]{msg}[/warn]")
        else:
            print(msg)

    # Identity
    identity = read_identity(handle, uid, debug)

    # Toolbox firmware
    fw_major = reg_read(handle, 0x00, debug)
    fw_minor = reg_read(handle, 0x01, debug)

    # 0xD0 extended registers
    params = {}
    for name, addr, desc, val_map in PARAM_MAP:
        val = d0_read(handle, addr, debug)
        if val is not None:
            params[name] = val  # (val_lo, val_hi)

    return {
        'uid': uid,
        'firmware': (fw_major, fw_minor),
        'identity': identity,
        'params': params,
    }


def write_start_address(handle, new_start, debug=False, dry_run=False, uid=None, log=True):
    """Read-modify-write the DMX start address without clobbering packed fields.

    0x0002 lo = start, 0x0002 hi = network resolution (0x30=8-bit, 0x20=16-bit).
    0x0001 hi = start mirror, 0x0001 lo = fail mode.
    Writes are refused if RDM discovery fails.
    """
    result = {
        "ok": False,
        "dry_run": dry_run,
        "uid": uid,
        "old_start": None,
        "new_start": new_start,
        "footprint": None,
        "resolution": None,
        "fail_mode": None,
        "rdm_start_before": None,
        "rdm_start_after": None,
        "verify": "fail",
        "error": None,
        "log_path": None,
    }

    if uid is None:
        uid = discover_driver(handle, debug=debug, fallback=False)
        result["uid"] = uid
        if uid is None:
            result["error"] = "RDM discovery failed. Refusing to write."
            return result

    identity = read_identity(handle, uid, debug=debug)
    footprint, rdm_start = device_info_fields(identity)
    result["footprint"] = footprint
    result["rdm_start_before"] = rdm_start

    err = validate_start_address(new_start, footprint)
    if err:
        result["error"] = err
        return result

    reg1 = d0_read(handle, 0x0001, debug=debug)
    reg2 = d0_read(handle, 0x0002, debug=debug)
    if reg1 is None or reg2 is None:
        result["error"] = (
            "Failed to read packed start-address registers 0x0001/0x0002. "
            "Refusing to write."
        )
        return result

    fail_lo, start_hi = reg1
    start_lo, res_hi = reg2
    result["old_start"] = start_lo
    result["fail_mode"] = fail_lo
    result["resolution"] = resolution_label(res_hi)
    if start_lo != start_hi:
        note = (
            f"Start-address copies disagree: 0x0002 lo={start_lo}, "
            f"0x0001 hi={start_hi}. Using 0x0002 lo as the current start."
        )
        if console:
            console.print(f"[warn]{note}[/warn]")
        else:
            print(note)

    def _log(verify):
        if log:
            result["log_path"] = append_program_log(
                uid, start_lo, new_start, result["footprint"],
                result["resolution"], verify,
            )

    if dry_run:
        result["ok"] = True
        result["verify"] = "dry-run"
        _log("dry-run")
        return result

    ok2 = d0_write(handle, 0x0002, new_start & 0xFF, res_hi, debug=debug)
    ok1 = d0_write(handle, 0x0001, fail_lo, new_start & 0xFF, debug=debug)
    if not (ok1 and ok2):
        result["error"] = (
            f"Write ACK missing (0x0002={'ok' if ok2 else 'no ACK'}, "
            f"0x0001={'ok' if ok1 else 'no ACK'})"
        )
        result["verify"] = "fail"
        _log("fail")
        return result

    rb1 = d0_read(handle, 0x0001, debug=debug)
    rb2 = d0_read(handle, 0x0002, debug=debug)
    identity2 = read_identity(handle, uid, debug=debug)
    footprint2, rdm_after = device_info_fields(identity2)
    if footprint2 is not None:
        result["footprint"] = footprint2
    result["rdm_start_after"] = rdm_after

    expected1 = (fail_lo, new_start & 0xFF)
    expected2 = (new_start & 0xFF, res_hi)
    regs_ok = rb1 == expected1 and rb2 == expected2
    if not regs_ok:
        result["verify"] = "fail"
        result["error"] = (
            f"Read-back mismatch: 0x0001={rb1} expected {expected1}, "
            f"0x0002={rb2} expected {expected2}"
        )
        _log("fail")
        return result

    if rdm_after is None:
        result["ok"] = True
        result["verify"] = "pass (RDM not read; power cycle may be needed)"
    elif rdm_after == new_start:
        result["ok"] = True
        result["verify"] = "pass"
    else:
        result["ok"] = True
        result["verify"] = "pass (RDM pending power cycle)"
    _log(result["verify"])
    return result


def write_param(handle, param_name, value, debug=False):
    """Write a parameter via 0xD0. Returns True if ACK received.

    Packed fields keep the other byte in the same register. Start address
    also updates the 0x0001 mirror.
    """
    if param_name == "dmx_start_address":
        if isinstance(value, tuple) and len(value) == 2:
            value = value[0]
        if not isinstance(value, int):
            return False
        return write_start_address(handle, value, debug=debug)["ok"]

    for name, addr, desc, val_map in PARAM_MAP:
        if name != param_name:
            continue
        if isinstance(value, int):
            val_lo = value & 0xFF
            val_hi = (value >> 8) & 0xFF
        elif isinstance(value, tuple) and len(value) == 2:
            val_lo, val_hi = value
        else:
            return False
        if name == "fail_mode":
            cur = d0_read(handle, addr, debug=debug)
            if cur is None:
                return False
            val_lo = value & 0xFF if isinstance(value, int) else val_lo
            val_hi = cur[1]
        elif name == "network_resolution":
            cur = d0_read(handle, addr, debug=debug)
            if cur is None:
                return False
            val_lo = cur[0]
            if isinstance(value, int) and value <= 0xFF:
                val_hi = value
        return d0_write(handle, addr, val_lo, val_hi, debug)
    return False



# ─── Driver profiles ─────────────────────────────────────────────────
# Clone known config registers onto new fixtures. Start-address bytes are
# never copied. Uncertain companion bytes are preserved on the target.

PROFILE_DIR = os.path.expanduser("~/eldotool-reads/profiles")
PROFILE_FORMAT = "eldotool-profile-v1"

# Parameters cloned from a profile. "lo" / "hi" / "both" is the byte that
# is confirmed fixture config. The other byte, if any, is preserved unless
# it is the start-address packing (handled separately).
PROFILE_CLONE = {
    "fail_mode": "lo",
    "interpolation": "lo",
    "dimming_curve": "lo",
    "ntc_throttling_temp": "lo",
    "power_scaling": "lo",
    "current_cs1": "both",
    "current_cs2": "both",
    "current_cs3": "both",
    "current_cs4": "both",
    "scene1_out12": "both",
    "scene1_out34": "both",
    "scene2_out12": "both",
    "scene2_out34": "both",
    "group4_scaling": "lo",
    "group4_mapping": "lo",
    "network_resolution": "hi",
}

# Companion bytes that moved with a known field in FluxTool (d0-frame.md)
# but whose other byte is not named. We write the mirrored config byte
# and preserve the unknown one on the target.
PROFILE_MIRRORS = (
    {"param": "network_resolution", "addr": 0x0004, "byte": "lo",
     "reason": "Resolution is stored twice: 0x0002 hi and 0x0004 lo."},
    {"param": "group4_scaling", "addr": 0x003E, "byte": "hi",
     "reason": "Group 4 scaling is stored twice: 0x003F lo and 0x003E hi."},
    {"param": "group4_mapping", "addr": 0x0052, "byte": "hi",
     "reason": "Group 4 mapping is stored twice: 0x0053 lo and 0x0052 hi."},
)

# High/unknown bytes we refuse to copy because they were only observed as
# "stayed the same" on one driver, not confirmed as config.
PROFILE_PRESERVE = (
    {"addr": 0x0037, "byte": "hi", "param": "interpolation",
     "reason": "0x0037 hi stayed 0xFF when interpolation changed; not confirmed as config."},
    {"addr": 0x004F, "byte": "hi", "param": "dimming_curve",
     "reason": "0x004F hi stayed 0x37 when the curve changed; not confirmed as config."},
    {"addr": 0x009D, "byte": "hi", "param": "ntc_throttling_temp",
     "reason": "0x009D hi stayed 0x19 when NTC changed; not confirmed as config."},
    {"addr": 0x00A7, "byte": "hi", "param": "power_scaling",
     "reason": "0x00A7 hi stayed 0x88 when power scaling changed; not confirmed as config."},
    {"addr": 0x003F, "byte": "hi", "param": "group4_scaling",
     "reason": "0x003F hi is not the scaling value (that is the lo byte); not named."},
    {"addr": 0x0053, "byte": "hi", "param": "group4_mapping",
     "reason": "0x0053 hi is not the mapping value (that is the lo byte); not named."},
    {"addr": 0x0004, "byte": "hi", "param": "network_resolution",
     "reason": "0x0004 lo is the resolution mirror; the high byte is unnamed."},
    {"addr": 0x003E, "byte": "lo", "param": "group4_scaling",
     "reason": "0x003E hi is the scaling mirror; the low byte is unnamed."},
    {"addr": 0x0052, "byte": "lo", "param": "group4_mapping",
     "reason": "0x0052 hi is the mapping mirror; the low byte is unnamed."},
)


def slugify_profile_name(name):
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "profile"


def looks_like_profile_path(spec):
    if not spec:
        return False
    expanded = os.path.expanduser(spec)
    if os.path.dirname(spec) not in ("", "."):
        return True
    if spec.startswith(".") or spec.startswith("~") or os.path.isabs(expanded):
        return True
    if spec.lower().endswith(".json") or "/" in spec or "\\" in spec:
        return True
    return False


def default_profile_path(name, directory=None):
    directory = directory or PROFILE_DIR
    return os.path.join(directory, slugify_profile_name(name) + ".json")


def resolve_profile_path(spec, for_save=False, directory=None):
    """Return (path, name_hint). name_hint is the display name when spec is a name."""
    directory = directory or PROFILE_DIR
    spec = (spec or "").strip()
    if not spec:
        raise ValueError("Profile name or path is empty")

    if looks_like_profile_path(spec):
        path = os.path.abspath(os.path.expanduser(spec))
        hint = Path(path).stem.replace("_", " ")
        return path, hint

    path = default_profile_path(spec, directory)
    if for_save:
        return path, spec
    if os.path.exists(path):
        return path, spec
    # Search saved profiles by the "name" field.
    if os.path.isdir(directory):
        wanted = spec.strip().lower()
        for entry in sorted(os.listdir(directory)):
            if not entry.lower().endswith(".json"):
                continue
            candidate = os.path.join(directory, entry)
            try:
                with open(candidate, "r") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if str(data.get("name") or "").strip().lower() == wanted:
                return candidate, spec
    if not for_save:
        raise FileNotFoundError(
            f'No profile named {spec!r} in {directory}. '
            f"Save one with --save-profile {spec!r}."
        )
    return path, spec


def _param_meta(name):
    for n, addr, desc, val_map in PARAM_MAP:
        if n == name:
            return addr, desc, val_map
    return None, None, None


def format_cloned_value(name, lo, hi):
    addr, desc, val_map = _param_meta(name)
    clone = PROFILE_CLONE.get(name)
    if name.startswith("current_cs"):
        raw = (hi << 8) | lo
        return f"{raw - 0x4000} mA"
    if name.startswith("scene"):
        return f"{lo}, {hi}"
    if name == "ntc_throttling_temp":
        return f"{lo} °C"
    if name == "power_scaling":
        return f"{lo} / 255"
    if name == "network_resolution":
        return resolution_label(hi)
    if name == "group4_mapping":
        return f"channel {lo + 1}"
    if name == "dmx_start_address":
        return str(lo)
    if name == "fail_mode" and val_map and lo in val_map:
        return val_map[lo]
    if clone == "lo" and val_map and lo in val_map:
        return val_map[lo]
    if clone == "hi" and val_map and hi in val_map:
        return val_map[hi]
    if clone == "hi":
        return f"0x{hi:02x}"
    return f"0x{lo:02x}"


def build_profile(params, uid=None, identity=None, name=None, mirrors=None):
    """Build a profile dict from a read_all_params-style params map.

    params: {name: (lo, hi)}
    mirrors: optional {addr: (lo, hi)} for 0x0004 / 0x003E / 0x0052
    """
    footprint, rdm_start = device_info_fields(identity or {})
    parameters = {}
    profile_name = name
    for name, policy in PROFILE_CLONE.items():
        if name not in params:
            continue
        lo, hi = params[name]
        addr, desc, val_map = _param_meta(name)
        entry = {
            "addr": f"0x{addr:04x}",
            "clone": policy,
        }
        if policy in ("lo", "both"):
            entry["lo"] = lo
        if policy in ("hi", "both"):
            entry["hi"] = hi
        entry["decoded"] = format_cloned_value(name, lo, hi)
        parameters[name] = entry

    excluded = [
        {
            "name": "dmx_start_address",
            "reason": "Per-fixture DMX start address; set by --batch --start. Never copied.",
        },
    ]
    for uname, info in FLUX_UNMAPPED.items():
        excluded.append({
            "name": uname,
            "reason": "Seen in FluxTool, but the register is not mapped. Not cloned.",
        })
    excluded.append({
        "name": "0x3FD2",
        "reason": "Read 1400 on the bench driver and did not track current or config changes. Possible device constant; not cloned.",
    })

    preserved = []
    for item in PROFILE_PRESERVE:
        addr = item["addr"]
        byte = item["byte"]
        src = None
        if mirrors and addr in mirrors:
            src = mirrors[addr][0] if byte == "lo" else mirrors[addr][1]
        else:
            for name, paddr, _, _ in PARAM_MAP:
                if paddr == addr and name in params:
                    src = params[name][0] if byte == "lo" else params[name][1]
                    break
        preserved.append({
            "addr": f"0x{addr:04x}",
            "byte": byte,
            "param": item["param"],
            "source_value": src,
            "reason": item["reason"],
        })

    mirror_info = []
    for item in PROFILE_MIRRORS:
        addr = item["addr"]
        entry = {
            "param": item["param"],
            "addr": f"0x{addr:04x}",
            "byte": item["byte"],
            "reason": item["reason"],
        }
        if mirrors and addr in mirrors:
            lo, hi = mirrors[addr]
            entry["source_lo"] = lo
            entry["source_hi"] = hi
        mirror_info.append(entry)

    return {
        "format": PROFILE_FORMAT,
        "name": profile_name or "",
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_uid": format_uid(uid) if uid else "",
        "source_rdm_start": rdm_start,
        "source_footprint": footprint,
        "parameters": parameters,
        "excluded": excluded,
        "preserved_bytes": preserved,
        "mirrors": mirror_info,
    }


def load_profile(path):
    with open(path, "r") as f:
        data = json.load(f)
    if not isinstance(data, dict) or "parameters" not in data:
        raise ValueError(f"{path} is not an eldotool profile")
    return data


def current_start_from_params(params, rdm_start=None):
    if "dmx_start_address" in params:
        return params["dmx_start_address"][0]
    return rdm_start


def profile_value(profile, name):
    entry = (profile.get("parameters") or {}).get(name)
    if not entry:
        return None
    policy = entry.get("clone") or PROFILE_CLONE.get(name)
    if policy == "both":
        return (entry["lo"], entry["hi"])
    if policy == "hi":
        return entry["hi"]
    return entry["lo"]


def diff_against_profile(params, profile, new_start, current_start=None, rdm_start=None):
    """Compare a live driver to a profile plus a planned start address.

    Returns a list of dicts: {name, current, current_s, desired, desired_s}.
    """
    if current_start is None:
        current_start = current_start_from_params(params, rdm_start)
    diffs = []
    if current_start != new_start:
        diffs.append({
            "name": "dmx_start_address",
            "current": current_start,
            "desired": new_start,
            "current_s": str(current_start),
            "desired_s": str(new_start),
        })
    for name, policy in PROFILE_CLONE.items():
        entry = (profile.get("parameters") or {}).get(name)
        if not entry or name not in params:
            continue
        lo, hi = params[name]
        if policy == "both":
            cur, des = (lo, hi), (entry["lo"], entry["hi"])
            same = cur == des
            cur_s = format_cloned_value(name, lo, hi)
            des_s = format_cloned_value(name, entry["lo"], entry["hi"])
        elif policy == "hi":
            cur, des = hi, entry["hi"]
            same = cur == des
            cur_s = format_cloned_value(name, lo, hi)
            des_s = format_cloned_value(name, lo, entry["hi"])
        else:
            cur, des = lo, entry["lo"]
            same = cur == des
            cur_s = format_cloned_value(name, lo, hi)
            des_s = format_cloned_value(name, entry["lo"], hi)
        if not same:
            diffs.append({
                "name": name,
                "current": cur,
                "desired": des,
                "current_s": cur_s,
                "desired_s": des_s,
            })
    return diffs


def planned_register_writes(params, profile, new_start, mirrors=None):
    """Return {addr: (lo, hi, reason)} for registers that need a write.

    Uses the live driver's current bytes for any preserved/unknown field.
    Start-address bytes are set to new_start, never taken from the profile.
    """
    mirrors = mirrors or {}
    err = validate_start_address(new_start, profile.get("source_footprint"))
    if err:
        raise ValueError(err)

    def current_pair(addr):
        if addr in mirrors:
            return list(mirrors[addr])
        for name, paddr, _, _ in PARAM_MAP:
            if paddr == addr and name in params:
                return list(params[name])
        return None

    # Start from the live image of every register we might touch.
    required = {0x0001, 0x0002}
    addrs = set(required)
    for name, policy in PROFILE_CLONE.items():
        addr, _, _ = _param_meta(name)
        if addr is not None:
            addrs.add(addr)
            required.add(addr)
    for item in PROFILE_MIRRORS:
        addrs.add(item["addr"])

    desired = {}
    missing = []
    for addr in addrs:
        cur = current_pair(addr)
        if cur is None:
            if addr in required:
                missing.append(addr)
            continue
        desired[addr] = cur  # [lo, hi], mutated below

    if missing:
        raise ValueError(
            "Failed to read register(s) "
            + ", ".join(f"0x{a:04x}" for a in sorted(missing))
        )

    # Packed start address + cloned fail mode / resolution.
    fail_lo = profile_value(profile, "fail_mode")
    if fail_lo is None:
        fail_lo = desired[0x0001][0]
    res_hi = profile_value(profile, "network_resolution")
    if res_hi is None:
        res_hi = desired[0x0002][1]
    desired[0x0001][0] = fail_lo
    desired[0x0001][1] = new_start & 0xFF
    desired[0x0002][0] = new_start & 0xFF
    desired[0x0002][1] = res_hi

    for name, policy in PROFILE_CLONE.items():
        if name in ("fail_mode", "network_resolution"):
            continue
        entry = (profile.get("parameters") or {}).get(name)
        addr, _, _ = _param_meta(name)
        if not entry or addr not in desired:
            continue
        if policy in ("lo", "both"):
            desired[addr][0] = entry["lo"]
        if policy in ("hi", "both"):
            desired[addr][1] = entry["hi"]

    for item in PROFILE_MIRRORS:
        addr = item["addr"]
        if addr not in desired:
            continue
        val = profile_value(profile, item["param"])
        if val is None:
            continue
        if item["byte"] == "lo":
            desired[addr][0] = val
        else:
            desired[addr][1] = val

    writes = {}
    for addr, pair in desired.items():
        cur = current_pair(addr)
        if cur is None:
            continue
        if tuple(pair) != tuple(cur):
            writes[addr] = (pair[0], pair[1])
    return writes


def print_profile_diff(diffs, profile_name=""):
    title = "Diff vs profile"
    if profile_name:
        title += f" {profile_name!r}"
    if not diffs:
        _out(f"  {title}: no differences (including start address).", "ok")
        return
    _out(f"  {title}:", "label")
    for item in diffs:
        _out(
            f"    {item['name']}: {item['current_s']} -> {item['desired_s']}",
            "value",
        )


def mismatch_summary(diffs):
    if not diffs:
        return ""
    parts = []
    for item in diffs:
        parts.append(f"{item['name']} {item['current_s']}->{item['desired_s']}")
    return "; ".join(parts)


def save_profile_from_driver(handle, spec, debug=False):
    """Read the connected driver and write a JSON profile. Read-only."""
    path, name_hint = resolve_profile_path(spec, for_save=True)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    uid = discover_driver(handle, debug=debug, fallback=False)
    if uid is None:
        _out("RDM discovery failed. Refusing to save a profile.", "error")
        return 1, None
    identity = read_identity(handle, uid, debug=debug)
    params = {}
    for name, addr, desc, val_map in PARAM_MAP:
        val = d0_read(handle, addr, debug=debug)
        if val is not None:
            params[name] = val
    mirrors = {}
    for item in PROFILE_MIRRORS:
        val = d0_read(handle, item["addr"], debug=debug)
        if val is not None:
            mirrors[item["addr"]] = val

    # If overwriting, keep an existing display name only when saving by path.
    name = name_hint
    if looks_like_profile_path(spec) and os.path.exists(path):
        try:
            existing = load_profile(path)
            if existing.get("name"):
                name = existing["name"]
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    if not looks_like_profile_path(spec):
        name = spec

    profile = build_profile(params, uid=uid, identity=identity, name=name, mirrors=mirrors)
    with open(path, "w") as f:
        json.dump(profile, f, indent=2)
        f.write("\n")

    n = len(profile["parameters"])
    x = len(profile["excluded"])
    _out(f"Saved profile {profile['name']!r} to {path}", "ok")
    _out(
        f"  UID {format_uid(uid)}  start {profile.get('source_rdm_start')}  "
        f"footprint {profile.get('source_footprint')}  "
        f"{n} cloned parameters, {x} excluded.",
        "dim",
    )
    for item in profile["excluded"]:
        _out(f"  excluded {item['name']}: {item['reason']}", "dim")
    _out(
        "  Uncertain companion bytes are recorded as preserved-on-target, not cloned.",
        "dim",
    )
    return 0, path


def apply_profile_to_driver(handle, profile, new_start, debug=False, dry_run=False,
                            uid=None, log=True):
    """Write differing profile registers plus the new start address. Verify all."""
    result = {
        "ok": False,
        "dry_run": dry_run,
        "uid": uid,
        "old_start": None,
        "new_start": new_start,
        "footprint": None,
        "resolution": None,
        "verify": "fail",
        "error": None,
        "log_path": None,
        "diffs": [],
        "writes": {},
        "mismatches_after": [],
        "rdm_start_after": None,
        "profile_name": profile.get("name") or "",
    }

    if uid is None:
        uid = discover_driver(handle, debug=debug, fallback=False)
        result["uid"] = uid
        if uid is None:
            result["error"] = "RDM discovery failed. Refusing to write."
            return result

    identity = read_identity(handle, uid, debug=debug)
    footprint, rdm_start = device_info_fields(identity)
    result["footprint"] = footprint
    result["rdm_start_before"] = rdm_start

    params = {}
    for name, addr, desc, val_map in PARAM_MAP:
        val = d0_read(handle, addr, debug=debug)
        if val is not None:
            params[name] = val
    mirrors = {}
    for item in PROFILE_MIRRORS:
        val = d0_read(handle, item["addr"], debug=debug)
        if val is not None:
            mirrors[item["addr"]] = val

    current_start = current_start_from_params(params, rdm_start)
    result["old_start"] = current_start
    if "network_resolution" in params:
        result["resolution"] = resolution_label(params["network_resolution"][1])
    elif 0x0002 in mirrors:
        result["resolution"] = resolution_label(mirrors[0x0002][1])

    err = validate_start_address(new_start, footprint if footprint is not None
                                 else profile.get("source_footprint"))
    if err:
        result["error"] = err
        return result

    try:
        writes = planned_register_writes(params, profile, new_start, mirrors=mirrors)
    except ValueError as exc:
        result["error"] = str(exc)
        return result

    diffs = diff_against_profile(
        params, profile, new_start, current_start=current_start, rdm_start=rdm_start,
    )
    result["diffs"] = diffs
    result["writes"] = writes

    def _log(verify, mismatches=""):
        if log:
            result["log_path"] = append_program_log(
                uid, current_start, new_start, result["footprint"],
                result["resolution"], verify,
                profile=result["profile_name"],
                mismatches=mismatches,
            )

    if dry_run:
        result["ok"] = True
        result["verify"] = "dry-run"
        _log("dry-run", mismatch_summary(diffs))
        return result

    failed = []
    for addr in sorted(writes):
        lo, hi = writes[addr]
        if not d0_write(handle, addr, lo, hi, debug=debug):
            failed.append(addr)
    if failed:
        result["error"] = "Write ACK missing for " + ", ".join(
            f"0x{a:04x}" for a in failed
        )
        result["verify"] = "fail"
        _log("fail", result["error"])
        return result

    # Read back everything we care about.
    params2 = {}
    for name, addr, desc, val_map in PARAM_MAP:
        val = d0_read(handle, addr, debug=debug)
        if val is not None:
            params2[name] = val
    identity2 = read_identity(handle, uid, debug=debug)
    footprint2, rdm_after = device_info_fields(identity2)
    if footprint2 is not None:
        result["footprint"] = footprint2
    result["rdm_start_after"] = rdm_after
    after = diff_against_profile(
        params2, profile, new_start,
        current_start=current_start_from_params(params2, rdm_after),
        rdm_start=rdm_after,
    )
    # RDM lag is not a cloned-register failure if 0xD0 start matches.
    stored = current_start_from_params(params2, None)
    rdm_lag = False
    leftover = []
    for item in after:
        if item["name"] == "dmx_start_address" and stored == new_start and rdm_after not in (None, new_start):
            rdm_lag = True
            continue
        leftover.append(item)
    result["mismatches_after"] = leftover

    if leftover:
        result["verify"] = "fail"
        result["error"] = "Read-back did not match profile: " + mismatch_summary(leftover)
        _log("fail", mismatch_summary(leftover))
        return result

    if rdm_lag or (stored == new_start and rdm_after not in (None, new_start)):
        result["ok"] = True
        result["verify"] = "pass (RDM pending power cycle)"
    elif rdm_after is None and stored == new_start:
        result["ok"] = True
        result["verify"] = "pass (RDM not read; power cycle may be needed)"
    else:
        result["ok"] = True
        result["verify"] = "pass"
    _log(result["verify"], "")
    return result


# ─── Display ─────────────────────────────────────────────────────────
def print_header(text):
    if console:
        console.print(f"\n[header]{'=' * 60}[/header]")
        console.print(f"[header]{text}[/header]")
        console.print(f"[header]{'=' * 60}[/header]")
    else:
        print(f"\n{'=' * 60}")
        print(f"{text}")
        print(f"{'=' * 60}")


def print_read_results(data):
    uid = data['uid']
    fw = data['firmware']
    identity = data['identity']
    params = data['params']

    print_header("eldoLED TOOLbox pro — Driver Read")

    if console:
        # Identity table
        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column("Parameter", style="label", no_wrap=True)
        table.add_column("Value", style="value")
        table.add_row("Driver UID", f"{uid[:2].hex()}:{uid[2:].hex()}")
        table.add_row("TOOLbox firmware", f"{fw[0]}.{fw[1]}" if fw else "unknown")

        if 'DEVICE_INFO' in identity and len(identity['DEVICE_INFO']) >= 19:
            d = identity['DEVICE_INFO']
            model = (d[2] << 8) | d[3]
            cat = (d[4] << 8) | d[5]
            sw = int.from_bytes(d[6:10], 'big')
            footprint = (d[10] << 8) | d[11]
            start = (d[14] << 8) | d[15]
            table.add_row("Protocol", f"{d[0]}.{d[1]}")
            table.add_row("Model", f"0x{model:04x}")
            table.add_row("Category", f"0x{cat:04x}")
            table.add_row("Software", f"0x{sw:010x}")
            table.add_row("DMX footprint", str(footprint))
            table.add_row("Start address", str(start))
            table.add_row("Sensors", str(d[18]))

        if 'MODEL' in identity:
            table.add_row("Model label", identity['MODEL'].rstrip(b'\x00').decode('ascii', 'replace'))
        if 'MANUFACTURER' in identity:
            table.add_row("Manufacturer", identity['MANUFACTURER'].rstrip(b'\x00').decode('ascii', 'replace'))
        if 'SENSOR_0' in identity and len(identity['SENSOR_0']) >= 5:
            s = identity['SENSOR_0']
            smin = int.from_bytes(s[4:6], 'big', signed=True)
            smax = int.from_bytes(s[6:8], 'big', signed=True)
            sname = s[13:].decode('ascii', 'replace') if len(s) > 13 else ''
            table.add_row("Sensor 0", f"type {s[1]} unit {s[2]} range {smin}..{smax} '{sname}'")

        console.print(table)

        # Extended parameters table
        print_header("Extended Parameters (0xD0 registers)")
        ptable = Table(show_header=True, box=None, padding=(0, 2))
        ptable.add_column("Parameter", style="param", no_wrap=True)
        ptable.add_column("Addr", style="addr", justify="right")
        ptable.add_column("Lo", justify="right")
        ptable.add_column("Hi", justify="right")
        ptable.add_column("Decoded", style="value")

        for name, addr, desc, val_map in PARAM_MAP:
            if name in params:
                vlo, vhi = params[name]
                decoded = f"0x{vlo:02x}"
                if name == "network_resolution":
                    decoded = f"{resolution_label(vhi)} (0x{vhi:02x})"
                elif name == "dmx_start_address":
                    decoded = str(vlo)
                elif val_map and vlo in val_map:
                    decoded = f"{val_map[vlo]} (0x{vlo:02x})"
                elif name.startswith("current_cs"):
                    raw = (vhi << 8) | vlo
                    decoded = f"{raw - 0x4000} mA (raw 0x{raw:04x})"
                elif name == "ntc_throttling_temp":
                    decoded = f"{vlo} °C"
                elif name == "power_scaling":
                    decoded = f"{vlo} / 255"
                ptable.add_row(name, f"0x{addr:04x}", f"0x{vlo:02x}", f"0x{vhi:02x}", decoded)

        console.print(ptable)
        console.print(f"\n[dim]Read complete. {len(params)} parameters read.[/dim]")

    else:
        # Plain text fallback
        print(f"  UID: {uid[:2].hex()}:{uid[2:].hex()}")
        print(f"  Firmware: {fw[0]}.{fw[1]}" if fw else "  Firmware: unknown")
        if 'DEVICE_INFO' in identity and len(identity['DEVICE_INFO']) >= 19:
            d = identity['DEVICE_INFO']
            print(f"  Start address: {(d[14] << 8) | d[15]}")
        if 'MODEL' in identity:
            print(f"  Model: {identity['MODEL'].rstrip(b'\\x00').decode('ascii', 'replace')}")
        if 'MANUFACTURER' in identity:
            print(f"  Manufacturer: {identity['MANUFACTURER'].rstrip(b'\\x00').decode('ascii', 'replace')}")
        print("\nExtended parameters:")
        for name, addr, desc, val_map in PARAM_MAP:
            if name in params:
                vlo, vhi = params[name]
                print(f"  0x{addr:04x} {name}: lo=0x{vlo:02x} hi=0x{vhi:02x}")


def print_write_result(name, addr, val_lo, val_hi, success):
    if console:
        status = "[ok]✓ written[/ok]" if success else "[error]✗ no ACK[/error]"
        console.print(f"  [param]{name}[/param] [addr]0x{addr:04x}[/addr] = 0x{val_lo:02x} 0x{val_hi:02x}  {status}")
        if success:
            console.print(f"  [dim]Value stored. May need driver power cycle to take effect.[/dim]")
    else:
        print(f"  {name} 0x{addr:04x} = 0x{val_lo:02x} 0x{val_hi:02x}  {'OK' if success else 'NO ACK'}")


# ─── Interactive menu ────────────────────────────────────────────────
def interactive_menu(handle, debug=False):
    """Interactive read/write menu with dark theme."""
    while True:
        print_header("eldoLED TOOLbox pro — Interactive")
        if console:
            console.print("[1] Read all parameters")
            console.print("[2] Write a parameter")
            console.print("[3] Dump to file")
            console.print("[4] Send DMX levels")
            console.print("[5] Quit")
            choice = Prompt.ask("\nChoice", default="1")
        else:
            print("1) Read all  2) Write  3) Dump  4) Send DMX  5) Quit")
            choice = input("Choice: ").strip()

        if choice == "1":
            data = read_all_params(handle, debug)
            print_read_results(data)

        elif choice == "2":
            if console:
                table = Table(show_header=True, box=None, padding=(0, 2))
                table.add_column("#", style="dim")
                table.add_column("Parameter", style="param")
                table.add_column("Addr", style="addr")
                table.add_column("Description")
                for i, (name, addr, desc, _) in enumerate(PARAM_MAP):
                    table.add_row(str(i), name, f"0x{addr:04x}", desc)
                console.print(table)

                idx = Prompt.ask("\nParameter #", default="0")
                try:
                    idx = int(idx)
                    name, addr, desc, val_map = PARAM_MAP[idx]
                except (ValueError, IndexError):
                    console.print("[error]Invalid selection[/error]")
                    continue

                if val_map:
                    for v, d in val_map.items():
                        console.print(f"  0x{v:02x} = {d}")
                console.print(f"\n[label]{name}[/label] at [addr]0x{addr:04x}[/addr]")
                console.print(f"[dim]{desc}[/dim]")
                val_str = Prompt.ask("New value (hex, e.g. 0x0c or decimal)", default="0")

                if val_str.startswith("0x") or val_str.startswith("0X"):
                    val = int(val_str, 16)
                else:
                    val = int(val_str)

                if not Confirm.ask(f"Write 0x{val:02x} to {name}?"):
                    continue
            else:
                for i, (name, addr, desc, _) in enumerate(PARAM_MAP):
                    print(f"  {i}: {name} (0x{addr:04x}) — {desc}")
                idx = int(input("Parameter #: "))
                name, addr, desc, val_map = PARAM_MAP[idx]
                val = int(input("New value (hex or dec): "), 0)
                if input(f"Write 0x{val:02x} to {name}? [y/N] ").lower() != 'y':
                    continue

            if name == "dmx_start_address":
                result = write_start_address(handle, val, debug=debug)
                print_start_address_result(result)
            else:
                success = write_param(handle, name, val, debug)
                print_write_result(name, addr, val & 0xFF, (val >> 8) & 0xFF, success)

        elif choice == "3":
            data = read_all_params(handle, debug)
            fname = os.path.expanduser(
                f"~/eldotool-reads/driver_{data['uid'].hex()}_"
                f"{time.strftime('%Y%m%d_%H%M%S')}.txt"
            )
            os.makedirs(os.path.dirname(fname), exist_ok=True)
            with open(fname, "w") as f:
                f.write(f"eldoLED driver read — {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"UID: {data['uid'][:2].hex()}:{data['uid'][2:].hex()}\n")
                fw = data['firmware']
                f.write(f"Firmware: {fw[0]}.{fw[1]}\n\n")
                f.write("Extended parameters (0xD0):\n")
                for name, _, _, _ in [(n, a, d, v) for n, a, d, v in PARAM_MAP if n in data['params']]:
                    vlo, vhi = data['params'][name]
                    f.write(f"  {name}: lo=0x{vlo:02x} hi=0x{vhi:02x}\n")
            if console:
                console.print(f"\n[ok]Saved to {fname}[/ok]")
            else:
                print(f"\nSaved to {fname}")

        elif choice == "4":
            if console:
                spec = Prompt.ask("Levels (CH=VAL, e.g. 1=128,2=64)", default="1=128,2=128,3=128,4=128")
                sec_s = Prompt.ask("Seconds to hold", default="4")
            else:
                spec = input("Levels (CH=VAL): ").strip()
                sec_s = input("Seconds to hold [4]: ").strip() or "4"
            try:
                levels = parse_dmx_levels(spec)
                seconds = float(sec_s)
            except ValueError as exc:
                if console:
                    console.print(f"[error]{exc}[/error]")
                else:
                    print(exc)
                continue
            if console:
                console.print(f"[warn]Streaming {levels} for {seconds:.1f}s. Fail mode takes over when it stops.[/warn]")
            else:
                print(f"Streaming {levels} for {seconds:.1f}s. Fail mode takes over when it stops.")
            sent, echo, _frame = send_dmx_levels(handle, levels, seconds=seconds, debug=debug)
            echo_b = echo[0] if echo else None
            if console:
                console.print(f"[ok]Sent {sent} frames. First echo byte: {echo_b:#04x}[/ok]" if echo_b is not None
                              else f"[error]Sent {sent} frames, no USB echo[/error]")
            else:
                print(f"Sent {sent} frames. First echo byte: {echo_b}")

        elif choice == "5":
            break


# ─── CLI helpers ────────────────────────────────────────────────────
def _out(msg, style=None):
    if console:
        console.print(f"[{style}]{msg}[/{style}]" if style else msg)
    else:
        print(msg)


def ask_line(message):
    try:
        if console and sys.stdin.isatty():
            return Prompt.ask(message, default="").strip()
        return input(message + " ").strip()
    except EOFError:
        return "q"


def ask_yes_no(message):
    try:
        if console and sys.stdin.isatty():
            return Confirm.ask(message, default=False)
        reply = input(message + " [y/N] ").strip().lower()
        return reply in ("y", "yes")
    except EOFError:
        return False


def print_start_address_result(result):
    uid_s = format_uid(result.get("uid"))
    fp = result.get("footprint")
    old = result.get("old_start")
    new = result.get("new_start")
    last = (new + fp - 1) if (new is not None and fp) else None
    range_s = f"{new}-{last}" if last is not None else str(new)
    if result.get("error"):
        _out(result["error"], "error")
    tag = "DRY-RUN" if result.get("dry_run") else "WRITE"
    _out(
        f"{tag}  UID {uid_s or '?'}  {old} -> {new}  "
        f"channels {range_s}  footprint {fp if fp is not None else '?'}  "
        f"{result.get('resolution') or '?'}  verify={result.get('verify')}"
    )
    if result.get("rdm_start_after") is not None:
        rdm = result["rdm_start_after"]
        if rdm == new:
            _out(f"RDM start address is {rdm}.", "ok")
        else:
            _out(
                f"RDM start address is still {rdm}. "
                "A power cycle may be needed before it matches the registers.",
                "warn",
            )
    elif result.get("ok") and not result.get("dry_run"):
        _out("RDM start address was not read back. A power cycle may be needed.", "warn")
    if result.get("log_path"):
        _out(f"Logged to {result['log_path']}", "dim")


def batch_program(handle, start, count, dry_run=False, debug=False, profile=None):
    err = validate_start_address(start)
    if err:
        _out(err, "error")
        return 1
    if type(count) is not int or count < 1:
        _out("--count must be an integer >= 1", "error")
        return 1

    next_addr = start
    seen = set()
    programmed = 0
    prefix = "DRY-RUN " if dry_run else ""
    profile_name = (profile or {}).get("name") or ""
    if profile:
        _out(
            f"{prefix}Batch: {count} driver(s) starting at {start}, "
            f"cloning profile {profile_name!r}. "
            "One powered driver on the programming cable at a time.",
            "header",
        )
    else:
        _out(
            f"{prefix}Batch: {count} driver(s) starting at {start}. "
            "One powered driver on the programming cable at a time.",
            "header",
        )

    while programmed < count:
        line = ask_line(
            f"[{programmed + 1}/{count}] Connect cable to next driver and press Enter (q to quit)"
        )
        if line.lower() in ("q", "quit"):
            _out(f"Stopped after {programmed} of {count}.", "warn")
            break

        uid = discover_driver(handle, debug=debug, fallback=False)
        if uid is None:
            _out(
                "RDM discovery failed. Check the cable and that the driver is powered. Not writing.",
                "error",
            )
            continue

        uid_key = uid.hex()
        identity = read_identity(handle, uid, debug=debug)
        footprint, rdm_start = device_info_fields(identity)
        used_default_fp = False
        if footprint is None:
            footprint = 4
            used_default_fp = True

        reg2 = d0_read(handle, 0x0002, debug=debug)
        stored_start = reg2[0] if reg2 else rdm_start
        res = resolution_label(reg2[1]) if reg2 else "?"

        last = next_addr + footprint - 1
        fp_note = " (default, not in DEVICE_INFO)" if used_default_fp else ""
        rdm_note = ""
        if rdm_start is not None and rdm_start != stored_start:
            rdm_note = f" (RDM {rdm_start})"
        _out(
            f"  UID {format_uid(uid)}  current start {stored_start}{rdm_note}  "
            f"footprint {footprint}{fp_note}  {res}",
            "label",
        )
        _out(f"  Proposed start {next_addr}  (channels {next_addr}-{last})", "value")

        if uid_key in seen:
            _out(
                "This UID was already programmed in this batch. "
                "Move the cable to the next driver.",
                "error",
            )
            continue

        verr = validate_start_address(next_addr, footprint)
        if verr:
            _out(verr, "error")
            return 1

        if profile:
            live_params = {}
            for name, addr, desc, val_map in PARAM_MAP:
                val = d0_read(handle, addr, debug=debug)
                if val is not None:
                    live_params[name] = val
            diffs = diff_against_profile(
                live_params, profile, next_addr,
                current_start=stored_start, rdm_start=rdm_start,
            )
            print_profile_diff(diffs, profile_name)
            n_writes = 0
            try:
                mirrors = {}
                for item in PROFILE_MIRRORS:
                    val = d0_read(handle, item["addr"], debug=debug)
                    if val is not None:
                        mirrors[item["addr"]] = val
                n_writes = len(planned_register_writes(
                    live_params, profile, next_addr, mirrors=mirrors,
                ))
            except ValueError as exc:
                _out(str(exc), "error")
                continue
            action = "Dry-run" if dry_run else "Write"
            prompt = (
                f"{action} profile {profile_name!r} and start {next_addr}"
                f" ({len(diffs)} diff(s), {n_writes} register write(s))?"
            )
            if not ask_yes_no(prompt):
                _out("Skipped. Address not consumed.", "warn")
                continue
            result = apply_profile_to_driver(
                handle, profile, next_addr, debug=debug, dry_run=dry_run,
                uid=uid, log=True,
            )
            print_profile_diff(result.get("diffs") or diffs, profile_name)
            if result.get("error"):
                _out(result["error"], "error")
            tag = "DRY-RUN" if dry_run else "WRITE"
            _out(
                f"{tag}  UID {format_uid(uid)}  {result.get('old_start')} -> {next_addr}  "
                f"verify={result.get('verify')}",
            )
            if result.get("log_path"):
                _out(f"Logged to {result['log_path']}", "dim")
        else:
            action = "Dry-run write" if dry_run else "Write"
            if not ask_yes_no(f"{action} start address {next_addr}?"):
                _out("Skipped. Address not consumed.", "warn")
                continue
            result = write_start_address(
                handle, next_addr, debug=debug, dry_run=dry_run, uid=uid, log=True,
            )
            print_start_address_result(result)

        if result["ok"]:
            seen.add(uid_key)
            programmed += 1
            step = result["footprint"] if result["footprint"] else footprint
            if profile and profile.get("source_footprint") and dry_run:
                # After a real write, resolution (and footprint) follow the
                # profile. In a dry-run, step the same way if it is known.
                step = result["footprint"] or profile.get("source_footprint") or step
            next_addr = next_addr + step
        else:
            _out("Verify failed. Address not consumed. Fix the issue or skip.", "error")

    _out(f"{prefix}Finished {programmed} of {count}. Next address would be {next_addr}.", "ok")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="eldotool2.py",
        description=(
            "Linux programmer for eldoLED POWERdrive drivers through the "
            "TOOLbox pro USB dongle (VID 04d8 PID ff00)."
        ),
        epilog=(
            "Writes and DMX change a live driver. Read first. Start-address "
            "writes update 0x0002 lo and 0x0001 hi without clobbering "
            "resolution or fail mode. Program log: ~/eldotool-reads/program_log.csv"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--read", action="store_true",
        help="Read identity and extended registers (default if no other action)",
    )
    parser.add_argument(
        "--write", nargs=2, metavar=("PARAM", "VALUE"),
        help="Write one parameter, e.g. dmx_start_address 37",
    )
    parser.add_argument(
        "--dmx", metavar="LEVELS",
        help="Stream DMX levels, e.g. 1=128,2=64",
    )
    parser.add_argument(
        "--seconds", type=float, default=3.0,
        help="Seconds to stream DMX (default: 3)",
    )
    parser.add_argument("--interactive", action="store_true", help="Interactive menu")
    parser.add_argument(
        "--batch", action="store_true",
        help="Program start addresses on one driver after another",
    )
    parser.add_argument(
        "--start", type=int, metavar="ADDR",
        help="First DMX start address for --batch",
    )
    parser.add_argument(
        "--count", type=int, metavar="N",
        help="Number of drivers to program in --batch",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Do everything except write (use with --batch or --write)",
    )
    parser.add_argument(
        "--save-profile", metavar="NAME_OR_FILE",
        help="Read the connected driver into a JSON profile (name like 'Sunco 4in' or a path)",
    )
    parser.add_argument(
        "--profile", metavar="NAME_OR_FILE",
        help="Clone this saved profile during --batch (name or path)",
    )
    parser.add_argument("--debug", action="store_true", help="Verbose USB packet logging")
    args = parser.parse_args(argv)
    if args.batch and (args.start is None or args.count is None):
        parser.error("--batch requires --start and --count")
    if args.dry_run and not (args.batch or args.write):
        parser.error("--dry-run requires --batch or --write")
    if (args.start is not None or args.count is not None) and not args.batch:
        parser.error("--start and --count are only valid with --batch")
    if args.profile and not args.batch:
        parser.error("--profile is only valid with --batch")
    if args.save_profile and (args.batch or args.write or args.dmx or args.interactive):
        parser.error("--save-profile cannot be combined with --batch, --write, --dmx, or --interactive")
    return args


def open_toolbox():
    """Open and claim the dongle. Returns (ctx, handle) or (None, None)."""
    ctx = ctypes.c_void_p()
    rc = libusb.libusb_init(ctypes.byref(ctx))
    if rc != 0:
        _out("libusb_init failed", "error")
        return None, None

    _out("Opening TOOLbox pro (VID 04d8 PID ff00)...", "header")
    handle = libusb.libusb_open_device_with_vid_pid(ctx, VID, PID)
    if not handle:
        _out("TOOLbox not found. Is it plugged in?", "error")
        libusb.libusb_exit(ctx)
        return None, None

    rc = libusb.libusb_claim_interface(handle, 0)
    if rc != 0:
        _out("Cannot claim USB interface. Close FluxTool/Wine first.", "error")
        libusb.libusb_close(handle)
        libusb.libusb_exit(ctx)
        return None, None

    _out("TOOLbox connected.", "ok")
    return ctx, handle


def close_toolbox(ctx, handle):
    if handle:
        libusb.libusb_release_interface(handle, 0)
        libusb.libusb_close(handle)
    if ctx:
        libusb.libusb_exit(ctx)


# ─── Main ───────────────────────────────────────────────────────────
def main(argv=None):
    args = parse_args(argv)

    ctx, handle = open_toolbox()
    if not handle:
        return 1

    debug = args.debug
    rc = 0
    try:
        if args.interactive:
            interactive_menu(handle, debug)
        elif args.save_profile:
            rc, _path = save_profile_from_driver(handle, args.save_profile, debug=debug)
        elif args.batch:
            profile = None
            if args.profile:
                try:
                    ppath, _hint = resolve_profile_path(args.profile)
                    profile = load_profile(ppath)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    _out(str(exc), "error")
                    rc = 1
                    profile = False
            if profile is not False:
                rc = batch_program(
                    handle, args.start, args.count, dry_run=args.dry_run,
                    debug=debug, profile=profile,
                )
        elif args.write:
            param_name, val_str = args.write
            val = int(val_str, 0)
            found = any(name == param_name for name, *_ in PARAM_MAP)
            if not found:
                _out(f"Unknown parameter: {param_name}", "error")
                rc = 1
            elif param_name == "dmx_start_address":
                result = write_start_address(
                    handle, val, debug=debug, dry_run=args.dry_run,
                )
                print_start_address_result(result)
                rc = 0 if result["ok"] else 1
            elif args.dry_run:
                _out("--dry-run is only implemented for dmx_start_address and --batch.", "error")
                rc = 1
            else:
                addr = next(a for n, a, *_ in PARAM_MAP if n == param_name)
                success = write_param(handle, param_name, val, debug)
                print_write_result(param_name, addr, val & 0xFF, (val >> 8) & 0xFF, success)
                rc = 0 if success else 1
        elif args.dmx is not None:
            levels = parse_dmx_levels(args.dmx)
            seconds = args.seconds
            _out(f"Streaming DMX {levels} for {seconds:.1f}s.", "warn")
            _out("Levels hold only while this runs. Then the driver uses its fail mode.", "dim")
            sent, echo, _frame = send_dmx_levels(handle, levels, seconds=seconds, debug=debug)
            echo_b = echo[0] if echo else None
            ok = echo_b == 0x93
            if ok:
                _out(f"{sent} frames, first echo {echo_b}  dongle accepted the frame", "ok")
            else:
                _out(f"{sent} frames, first echo {echo_b}  unexpected USB echo", "error")
                rc = 1
        else:
            data = read_all_params(handle, debug)
            print_read_results(data)
    finally:
        close_toolbox(ctx, handle)
        _out("Done.", "dim")
    return rc


if __name__ == "__main__":
    sys.exit(main())
