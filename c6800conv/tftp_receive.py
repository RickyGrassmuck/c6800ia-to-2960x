#!/usr/bin/env python3
"""Minimal upload-only TFTP server (RFC 1350 WRQ, octet mode, optional blksize).

Used by c6800-convert to receive the backup of the old Instant Access firmware
(`archive tar /create tftp://...` on the switch). Self-contained: run with python3 -I.

Usage:
  tftp_receive.py BIND_IP DEST_DIR --name FILE --peer SWITCH_IP [--uid N --gid N] [--max-bytes N]

Hardening (it's started with sudo because TFTP uses port 69):
  * drops root (to --uid/--gid) right after binding port 69, before handling any packet;
  * accepts exactly one file name, only from the switch's address, up to --max-bytes;
  * writes to a new <name>.part (O_EXCL|O_NOFOLLOW, never through an existing file or
    symlink) and renames it only when complete; exits after one successful upload.
"""
import argparse
import os
import socket
import struct
import sys

RRQ, WRQ, DATA, ACK, ERROR, OACK = 1, 2, 3, 4, 5, 6


def err(sock, addr, code, msg):
    sock.sendto(struct.pack("!HH", ERROR, code) + msg.encode() + b"\0", addr)


def drop_privileges(uid, gid):
    if os.geteuid() != 0:
        return
    if uid is None or gid is None or uid == 0:
        sys.exit("refusing to keep running as root: pass --uid/--gid of a normal user")
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if os.geteuid() == 0 or os.getuid() == 0:
        sys.exit("failed to drop root privileges")


def handle(req, addr, a):
    """Receive one upload. Returns True when the expected file arrived complete."""
    if len(req) < 4:
        return False
    op = struct.unpack("!H", req[:2])[0]
    parts = req[2:].split(b"\0")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((a.bind_ip, 0))
    s.settimeout(10)
    try:
        if op != WRQ or len(parts) < 2:
            err(s, addr, 4, "upload only")
            return False
        name = parts[0].decode(errors="replace")
        if os.path.basename(name) != a.name:
            print(f"refused upload of {name!r} (only {a.name} is expected)", flush=True)
            err(s, addr, 2, "unexpected file name")
            return False
        if parts[1].decode(errors="replace").lower() != "octet":
            err(s, addr, 0, "octet only")
            return False
        opts = {}
        for i in range(2, len(parts) - 1, 2):
            if parts[i]:
                opts[parts[i].decode(errors="replace").lower()] = parts[i + 1].decode(errors="replace")
        blksize = 512
        if "blksize" in opts:
            try:
                blksize = max(8, min(int(opts["blksize"]), 65464))
            except ValueError:
                blksize = 512
            s.sendto(struct.pack("!H", OACK) + b"blksize\0" + str(blksize).encode() + b"\0", addr)
        else:
            s.sendto(struct.pack("!HH", ACK, 0), addr)

        final = os.path.join(a.dest, a.name)
        part = final + ".part"
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        except FileExistsError:
            os.unlink(part)            # leftover from an aborted attempt (O_NOFOLLOW: not followed)
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        print(f"receiving {a.name} from {addr[0]} (blksize {blksize})", flush=True)
        expected, total, ok = 1, 0, False
        with os.fdopen(fd, "wb") as f:
            while True:
                try:
                    pkt, src = s.recvfrom(blksize + 4)
                except socket.timeout:
                    print(f"TIMEOUT after {total} bytes; incomplete upload discarded", flush=True)
                    break
                if src != addr or len(pkt) < 4:
                    continue
                o, blk = struct.unpack("!HH", pkt[:4])
                if o == ERROR:
                    print(f"client error: {pkt[4:-1]!r}", flush=True)
                    break
                if o != DATA:
                    continue
                if blk == expected % 65536:
                    data = pkt[4:]
                    if total + len(data) > a.max_bytes:
                        err(s, addr, 3, "file too large")
                        print(f"refused: upload larger than {a.max_bytes} bytes", flush=True)
                        break
                    f.write(data)
                    total += len(data)
                    expected += 1
                    s.sendto(struct.pack("!HH", ACK, blk), addr)
                    if len(data) < blksize:
                        ok = True
                        break
                else:                  # duplicate: re-ACK
                    s.sendto(struct.pack("!HH", ACK, blk), addr)
        if not ok:
            os.unlink(part)
            return False
        if os.path.lexists(final):
            os.unlink(final)           # removes a symlink itself, never its target
        os.rename(part, final)
        print(f"DONE {a.name}: {total} bytes -> {final}", flush=True)
        return True
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="upload-only TFTP server for one expected file")
    ap.add_argument("bind_ip")
    ap.add_argument("dest")
    ap.add_argument("--name", required=True, help="the only file name accepted")
    ap.add_argument("--peer", required=True, help="the only client address accepted")
    ap.add_argument("--uid", type=int)
    ap.add_argument("--gid", type=int)
    ap.add_argument("--max-bytes", type=int, default=128 * 1024 * 1024)
    a = ap.parse_args()
    if os.path.basename(a.name) != a.name or a.name in ("", ".", ".."):
        sys.exit("--name must be a plain file name")
    if not os.path.isdir(a.dest):
        sys.exit(f"{a.dest} is not a directory")

    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.bind_ip, 69))
    drop_privileges(a.uid, a.gid)
    print(f"upload-only TFTP listening on {a.bind_ip}:69 for {a.name} from {a.peer}, saving to {a.dest}, "
          f"uid {os.getuid()}, pid {os.getpid()}", flush=True)
    while True:
        req, addr = srv.recvfrom(1024)
        if addr[0] != a.peer:
            continue                   # silently ignore everyone but the switch
        try:
            if handle(req, addr, a):
                return
        except Exception as e:  # keep serving after a bad request
            print(f"error: {e}", flush=True)


if __name__ == "__main__":
    main()
