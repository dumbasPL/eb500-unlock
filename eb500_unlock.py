#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: 0BSD
"""Unlock and dump Weintek EB500 / MT500 HMI projects over the serial port.

The panel accepts a 4-byte flash write without authentication.  `unlock`
clears the upload-password fields in the system-parameter section and
invalidates the 256-byte project header; after a power-cycle the panel
rebuilds the header with no upload password required.  `dump` then reads the
complete project into EasyDownLoad's .eob format.

Link: 8E1, 38400 or 115200.  Tested on a Weintek MT506 with EasyBuilder 500
V2.7.4 through an FTDI FT232R adapter.  Requires pyserial.
"""

import argparse
import os
import struct
import sys
import time

MAGIC = b"\x60\x71\x17\x06"

HEADER_ADDR = 0x0101FE00
HEADER_LEN = 256
HEADER_FLAG = HEADER_ADDR + 0x10

UPLOAD_PW_OFFSET = 116
UPLOAD_PW_ENABLE_OFFSET = 112

ST_OK = 0x06
ST_FRAME = 0x15
ST_FAIL = 0xF5
ST_PASSWORD = 0xF6

STATUS_NAMES = {
    ST_OK: "OK",
    ST_FRAME: "frame/checksum error",
    ST_FAIL: "operation failed",
    ST_PASSWORD: "password error",
}

STARTUP_TIMEOUT = 15.0
STARTUP_INTERVAL = 1.0


# --------------------------------------------------------------------------
# serial port discovery
# --------------------------------------------------------------------------

def available_ports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return list(list_ports.comports())


def describe_port(p):
    vid = "VID:PID=%04X:%04X" % (p.vid, p.pid) if (p.vid is not None and p.pid is not None) else "VID:PID=----:----"
    desc = p.description or p.manufacturer or ""
    return "%-24s %s  %s" % (p.device, vid, desc)


def pick_port():
    """Auto-select an FTDI adapter or the only serial port."""
    ports = available_ports()
    if not ports:
        raise SystemExit(
            "no serial port found; specify one with --port\n"
            "  Windows: --port COM5\n"
            "  Linux  : --port /dev/ttyUSB0"
        )
    ftdi = [p for p in ports if p.vid == 0x0403]
    if len(ftdi) == 1:
        print("auto-selected FTDI port %s (%s)" % (ftdi[0].device, ftdi[0].description or ""))
        return ftdi[0].device
    if len(ports) == 1:
        print("auto-selected port %s (%s)" % (ports[0].device, ports[0].description or ""))
        return ports[0].device
    lines = ["multiple serial ports found; select one with --port:"]
    lines += ["  " + describe_port(p) for p in ports]
    raise SystemExit("\n".join(lines))


# --------------------------------------------------------------------------
# frame builders
# --------------------------------------------------------------------------

def sync_frame(cmd):
    return MAGIC + bytes((cmd, 0, 0, 0))


def read_frame(addr, length):
    """16-byte block-read request.  length must be 1..256."""
    if not 1 <= length <= 256:
        raise ValueError("length must be 1..256")
    body = bytes((0xA2, (length >> 8) & 0xFF, length & 0xFF)) + struct.pack("<I", addr & 0xFFFFFFFF)
    return MAGIC + b"\x00\x00\x08\x00" + body + bytes((sum(body) & 0xFF,))


def password_frame(pw):
    """13-byte password frame; the panel stores a 32-bit integer."""
    return MAGIC + b"\x1C\x00\x05\x00\x01" + struct.pack("<I", pw & 0xFFFFFFFF)


def flash_write_cmd_frame(addr, length):
    """A1 write command: address + 16-bit big-endian length."""
    if not 1 <= length <= 256:
        raise ValueError("length must be 1..256")
    body = bytes((0xA1, (length >> 8) & 0xFF, length & 0xFF)) + struct.pack("<I", addr & 0xFFFFFFFF)
    return MAGIC + b"\x00\x00\x08\x00" + body + bytes((sum(body) & 0xFF,))


def flash_write_data_frame(data):
    """Type-2 data frame: 8-byte header, 256-byte data area, one extra byte."""
    if not 1 <= len(data) <= 256:
        raise ValueError("data length must be 1..256")
    f = bytearray(265)
    f[0:4] = MAGIC
    f[4:8] = b"\x00\x00\x01\x01"
    f[8:8 + len(data)] = data
    f[8 + len(data)] = sum(data) & 0xFF
    return bytes(f)


# --------------------------------------------------------------------------
# project header
# --------------------------------------------------------------------------

def parse_header(data):
    if len(data) < 152:
        raise ValueError("short header: %d bytes" % len(data))
    return {
        "magic": struct.unpack_from("<I", data, 0)[0],
        "upload_pw_required": struct.unpack_from("<I", data, 16)[0],
        "download_password": struct.unpack_from("<I", data, 28)[0],
        "image_base": struct.unpack_from("<I", data, 48)[0],
        "image_size": struct.unpack_from("<I", data, 52)[0],
        "sec7_base": struct.unpack_from("<I", data, 88)[0],
        "sec7_size": struct.unpack_from("<I", data, 92)[0],
        "sec6_base": struct.unpack_from("<I", data, 96)[0],
        "sec6_size": struct.unpack_from("<I", data, 100)[0],
        "windows": struct.unpack_from("<I", data, 148)[0],
    }


def print_header(h):
    print("project header")
    print("  magic                   : 0x%08X" % h["magic"])
    print("  upload password required: %s" % ("YES" if h["upload_pw_required"] else "no"))
    print("  download password       : %u (0x%08X)" % (h["download_password"], h["download_password"]))
    print("  section 6               : 0x%08X, %u bytes" % (h["sec6_base"], h["sec6_size"]))
    print("  section 7               : 0x%08X, %u bytes" % (h["sec7_base"], h["sec7_size"]))
    print("  image                   : 0x%08X, %u bytes" % (h["image_base"], h["image_size"]))
    print("  windows                 : %u" % h["windows"])


# --------------------------------------------------------------------------
# serial link
# --------------------------------------------------------------------------

class LinkError(Exception):
    pass


class Link:
    def __init__(self, port, baud, verbose=False):
        try:
            import serial
        except ImportError:
            raise SystemExit(
                "pyserial is required:\n"
                "  pip install pyserial\n"
                "  Linux: sudo apt install python3-serial"
            )
        self.baud = baud
        self.verbose = verbose
        try:
            self.ser = serial.serial_for_url(
                port,
                baudrate=baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_EVEN,
                stopbits=serial.STOPBITS_ONE,
                timeout=2.0,
                write_timeout=2.0,
            )
        except (serial.SerialException, ValueError) as e:
            hint = ""
            if os.name == "posix":
                hint = ("\nLinux hint: add your user to the 'dialout' group:\n"
                        "  sudo usermod -aG dialout $USER\n"
                        "then log out and back in.")
            raise SystemExit("cannot open %s: %s%s" % (port, e, hint))
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()
        # EasyManager/EasyDownLoad assert DTR and RTS (FTDI modem control 0x0101).
        try:
            self.ser.dtr = True
            self.ser.rts = True
        except Exception:
            pass

    def close(self):
        # Closing a tty with HUPCL set drops DTR, which resets some panels.
        try:
            if os.name == "posix":
                import termios
                fd = self.ser.fileno()
                attrs = termios.tcgetattr(fd)
                attrs[2] &= ~termios.HUPCL
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            try:
                self.ser.dtr = True
                self.ser.rts = True
            except Exception:
                pass
        except Exception:
            pass
        try:
            self.ser.close()
        except Exception:
            pass

    def set_baud(self, baud):
        self.ser.baudrate = baud
        time.sleep(0.03)

    def log(self, *a):
        if self.verbose:
            print("[link]", *a)

    def write(self, data):
        self.log("TX", data.hex(" "))
        self.ser.write(data)
        self.ser.flush()

    def read_byte(self, timeout=None):
        old = self.ser.timeout
        if timeout is not None:
            self.ser.timeout = timeout
        try:
            b = self.ser.read(1)
        finally:
            self.ser.timeout = old
        if not b:
            raise LinkError("timeout waiting for status byte")
        self.log("RX", b.hex(" "))
        return b[0]

    def read_exact(self, n, timeout=3.0):
        out = bytearray()
        deadline = time.time() + timeout
        while len(out) < n:
            remain = deadline - time.time()
            if remain <= 0:
                raise LinkError("timeout (%d/%d bytes)" % (len(out), n))
            self.ser.timeout = min(remain, 0.5)
            chunk = self.ser.read(n - len(out))
            if chunk:
                out += chunk
        self.log("RX", bytes(out[:32]).hex(" "), "... (%d bytes)" % n if n > 32 else "")
        return bytes(out)

    def drain(self, quiet=0.05, maximum=2.0):
        """Read and discard until the line is quiet for `quiet` seconds."""
        end = time.time() + maximum
        last = time.time()
        junk = bytearray()
        while time.time() < end:
            self.ser.timeout = 0.02
            b = self.ser.read(512)
            if b:
                junk += b
                last = time.time()
            elif time.time() - last >= quiet:
                break
        if junk:
            self.log("drain", junk[:64].hex(" "), ("... %d bytes" % len(junk)) if len(junk) > 64 else "")
        return bytes(junk)

    def sync(self):
        """Reproduce EasyManager's baud sequence, then leave the port at self.baud."""
        cmd = 0x02 if self.baud == 38400 else 0x15
        for rate in (38400, 115200):
            self.set_baud(rate)
            self.write(sync_frame(cmd))
            time.sleep(0.05)
            self.drain(0.02, 0.2)
        self.set_baud(self.baud)
        time.sleep(0.03)

    def read_block(self, addr, length, timeout=3.0):
        """Read 1..256 bytes.  Returns bytes or raises LinkError."""
        self.drain(0.01, 0.1)
        self.write(read_frame(addr, length))
        status = self.read_byte(timeout=timeout)
        if status != ST_OK:
            raise LinkError("status 0x%02X (%s)" % (status, STATUS_NAMES.get(status, "unknown")))
        data = self.read_exact(length, timeout)
        csum = self.read_exact(1, timeout)[0]
        if (sum(data) & 0xFF) != csum:
            raise LinkError("checksum mismatch (got %02X, want %02X)" % (csum, sum(data) & 0xFF))
        return data

    def read_header(self):
        return self.read_block(HEADER_ADDR, HEADER_LEN)

    def send_password(self, pw):
        self.write(password_frame(pw))
        time.sleep(0.01)

    def write_flash(self, addr, data, status_timeout=0.8):
        """Send A1 + type-2 data.  Returns the status bytes received.

        Accepted without authentication.  It is a raw NOR-flash program: only
        1 -> 0 bit changes are possible; setting bits requires an erase and
        fails with 0xF5.
        """
        self.write(flash_write_cmd_frame(addr, len(data)))
        self.write(flash_write_data_frame(data))
        time.sleep(0.02)
        statuses = []
        for _ in range(2):
            try:
                statuses.append(self.read_byte(timeout=status_timeout))
            except LinkError:
                break
        return statuses


# --------------------------------------------------------------------------
# high-level operations
# --------------------------------------------------------------------------

def wait_ready(link, timeout=STARTUP_TIMEOUT, interval=STARTUP_INTERVAL, verbose=False):
    """Retry the header read until the panel answers.

    Closing the tty drops DTR on the FTDI adapter and resets the HMI; it needs
    a few seconds to boot before the next session works.
    """
    deadline = time.time() + max(0.0, timeout)
    attempt = 0
    while True:
        try:
            return link.read_header()
        except LinkError as e:
            attempt += 1
            if time.time() >= deadline:
                raise
            if verbose:
                print("[startup] header read %d failed (%s); retrying..." % (attempt, e))
            time.sleep(max(0.0, interval))


def open_link(args):
    link = Link(args.port, args.baud, args.verbose)
    try:
        link.sync()
        header = wait_ready(link, verbose=args.verbose)
        return link, header
    except Exception:
        link.close()
        raise


def read_section(link, label, base, size):
    data = bytearray()
    last_report = 0
    while len(data) < size:
        n = min(256, size - len(data))
        data += link.read_block(base + len(data), n)
        if len(data) - last_report >= 16384 or len(data) == size:
            print("  %s: %d/%d bytes" % (label, len(data), size))
            last_report = len(data)
    return bytes(data)


def fmt_status(statuses):
    return " ".join("0x%02X" % x for x in statuses) or "(none)"


def cmd_recon(args):
    link, header = open_link(args)
    try:
        print("port %s @ %d baud" % (args.port, args.baud))
        print_header(parse_header(header))
    finally:
        link.close()
    return 0


def cmd_unlock(args):
    """Clear the upload password and force a header rebuild at boot.

    Default sequence:
      1. clear sec7+116 (password) to 0
      2. clear sec7+112 (field labeled enable) to 0
      3. invalidate the 256-byte header flag at 0x0101FE10
    Then power-cycle.  The header write returns 0xF5 and the header read is
    temporarily garbled; at boot the panel rebuilds the header from sec7.
    """
    link, header = open_link(args)
    try:
        h = parse_header(header)
        print_header(h)
        if not h["upload_pw_required"]:
            print("no upload password required; nothing to do")
            return 0

        pw_addr = h["sec7_base"] + UPLOAD_PW_OFFSET
        enable_addr = h["sec7_base"] + UPLOAD_PW_ENABLE_OFFSET

        print("clearing upload password at 0x%08X" % pw_addr)
        st = link.write_flash(pw_addr, b"\x00\x00\x00\x00")
        print("  status:", fmt_status(st))
        if not st or st[0] != ST_OK:
            print("password write was not acknowledged; aborting")
            return 2

        print("clearing enable field at 0x%08X" % enable_addr)
        st = link.write_flash(enable_addr, b"\x00\x00\x00\x00")
        print("  status:", fmt_status(st))
        if not st or st[0] != ST_OK:
            print("warning: enable-field write was not acknowledged")

        if args.no_header_reset:
            print("skipped header invalidation (--no-header-reset)")
        else:
            print("invalidating header flag at 0x%08X" % HEADER_FLAG)
            st = link.write_flash(HEADER_FLAG, b"\x00\x00\x00\x00")
            print("  status:", fmt_status(st), "(0xF5 on the data phase is expected)")

        print()
        print("POWER-CYCLE the HMI now.")
        if args.no_header_reset:
            print("After boot the panel will still require password 0:")
            print("  dump --password 0 --out old_config")
        else:
            print("After boot, recon should report 'upload password required: no'")
            print("and dump needs no password.")
    finally:
        link.close()
    return 0


def cmd_dump(args):
    link, header = open_link(args)
    try:
        h = parse_header(header)
        print_header(h)
        if args.password is not None:
            pw = int(args.password, 0)
            print("authenticating with %u (0x%08X)" % (pw, pw & 0xFFFFFFFF))
            link.send_password(pw)
        print("reading project")
        sec6 = read_section(link, "section 6", h["sec6_base"], h["sec6_size"])
        sec7 = read_section(link, "section 7", h["sec7_base"], h["sec7_size"])
    except LinkError as e:
        print("read failed:", e)
        print("if this is a password error, run `unlock` first (or pass --password N)")
        return 2
    finally:
        link.close()

    path = args.out if args.out.lower().endswith(".eob") else args.out + ".eob"
    # EasyDownLoad's upload file: dword size6, dword size7, section6, section7
    with open(path, "wb") as f:
        f.write(struct.pack("<II", len(sec6), len(sec7)))
        f.write(sec6)
        f.write(sec7)
    print("wrote %s (%d bytes)" % (path, 8 + len(sec6) + len(sec7)))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Unlock and dump Weintek EB500/MT500 HMI projects")
    ap.add_argument("--port", help="serial port: COM5 (Windows) or /dev/ttyUSB0 (Linux); auto-detect if omitted")
    ap.add_argument("--baud", type=int, choices=(38400, 115200), default=115200,
                    help="link baud (default: 115200)")
    ap.add_argument("--verbose", action="store_true", help="trace serial frames")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("recon", help="read and print the project header")
    p.set_defaults(func=cmd_recon)

    p = sub.add_parser("unlock", help="remove the upload password requirement (power-cycle required)")
    p.add_argument("--no-header-reset", action="store_true",
                   help="skip the header invalidation; the panel will still require password 0")
    p.set_defaults(func=cmd_unlock)

    p = sub.add_parser("dump", help="dump the project to a .eob file")
    p.add_argument("--password", help="upload password, if the panel still requires one")
    p.add_argument("--out", default="eb500_dump", help="output prefix or .eob path (default: eb500_dump)")
    p.set_defaults(func=cmd_dump)

    args = ap.parse_args()
    if not args.port:
        args.port = pick_port()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except LinkError as e:
        print("link error:", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
