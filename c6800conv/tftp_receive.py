#!/usr/bin/env python3
"""Minimal upload-only TFTP server (RFC 1350 WRQ, octet mode, optional blksize).

Used by c6800-convert to receive the backup of the old Instant Access firmware
(`archive tar /create tftp://...` on the switch). Self-contained: run with python3 -I.

Usage: tftp_receive.py <bind_ip> <dest_dir> [owner_uid owner_gid]
Only accepts writes; refuses reads. Strips any path from the requested filename.
"""
import os, socket, struct, sys

RRQ, WRQ, DATA, ACK, ERROR, OACK = 1, 2, 3, 4, 5, 6

def err(sock, addr, code, msg):
    sock.sendto(struct.pack("!HH", ERROR, code) + msg.encode() + b"\0", addr)

def handle(req, addr, bind_ip, dest, owner):
    op = struct.unpack("!H", req[:2])[0]
    parts = req[2:].split(b"\0")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((bind_ip, 0))
    s.settimeout(10)
    if op != WRQ or len(parts) < 2:
        err(s, addr, 4, "upload only"); return
    name = os.path.basename(parts[0].decode(errors="replace")) or "upload.bin"
    mode = parts[1].decode().lower()
    if mode != "octet":
        err(s, addr, 0, "octet only"); return
    opts = {parts[i].decode().lower(): parts[i + 1].decode()
            for i in range(2, len(parts) - 1, 2) if parts[i]}
    blksize = 512
    if "blksize" in opts:
        blksize = max(8, min(int(opts["blksize"]), 65464))
        s.sendto(struct.pack("!H", OACK) + b"blksize\0" + str(blksize).encode() + b"\0", addr)
    else:
        s.sendto(struct.pack("!HH", ACK, 0), addr)
    path = os.path.join(dest, name)
    print(f"receiving {name} from {addr[0]} (blksize {blksize})", flush=True)
    expected, total = 1, 0
    with open(path, "wb") as f:
        while True:
            try:
                pkt, a = s.recvfrom(blksize + 4)
            except socket.timeout:
                print(f"TIMEOUT after {total} bytes — incomplete: {path}", flush=True); return
            if a != addr:
                continue
            o, blk = struct.unpack("!HH", pkt[:4])
            if o == ERROR:
                print(f"client error: {pkt[4:-1]!r}", flush=True); return
            if o != DATA:
                continue
            if blk == expected % 65536:
                data = pkt[4:]
                f.write(data); total += len(data); expected += 1
                s.sendto(struct.pack("!HH", ACK, blk), addr)
                if len(data) < blksize:
                    break
            else:  # duplicate: re-ACK
                s.sendto(struct.pack("!HH", ACK, blk), addr)
    if owner:
        os.chown(path, *owner)
    print(f"DONE {name}: {total} bytes -> {path}", flush=True)

def main():
    bind_ip, dest = sys.argv[1], sys.argv[2]
    owner = (int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else None
    os.makedirs(dest, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_ip, 69))
    print(f"upload-only TFTP listening on {bind_ip}:69, saving to {dest}, pid {os.getpid()}", flush=True)
    while True:
        req, addr = srv.recvfrom(1024)
        try:
            handle(req, addr, bind_ip, dest, owner)
        except Exception as e:  # keep serving
            print(f"error: {e}", flush=True)

if __name__ == "__main__":
    main()
