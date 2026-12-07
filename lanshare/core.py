"""LANShare core: auto-discovery, sender and receiver (no GUI imports, usable from the CLI too).

Wire protocol (TCP, port 5002)
  S->R  header   [4-byte len][JSON {app, name, dirs:[...], files:[{path,size}], total}]
  R->S  reply    {"accept": true} | {"accept": false, "error": "..."}   (e.g. not enough disk space)
  S->R  for each file: <size> raw bytes + 32-byte SHA-256 digest of those bytes
  R->S  result   {"ok": true} | {"ok": false, "error": "..."}
Discovery (UDP broadcast, port 5003): the receiver announces {app,name,port} once per second on every
local interface; senders listen and list the PCs they hear. Works over a bare Ethernet cable, where
Windows/macOS/Linux self-assign 169.254.x.x addresses, so no manual IP setup is needed.
"""
import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import socket
import struct
import sys
import threading
import time

APP = "LANSHARE1"
TCP_PORT = 5002
DISC_PORT = 5003
CHUNK = 1 << 20
SOCK_BUF = 4 << 20


class TransferError(Exception):
    pass


# ----------------------------------------------------------------------------- helpers
def human_bytes(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def human_speed(bps):
    return f"{bps / 1e6:.1f} MB/s  ({bps * 8 / 1e6:.0f} Mbps)"


def send_msg(sock, obj):
    d = json.dumps(obj).encode()
    sock.sendall(struct.pack("!I", len(d)) + d)


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise ConnectionError("connection closed by the other PC")
        buf += c
    return bytes(buf)


def recv_msg(sock):
    (n,) = struct.unpack("!I", recv_exact(sock, 4))
    if n > 64 << 20:
        raise TransferError("header too large")
    return json.loads(recv_exact(sock, n).decode())


def tune(sock):
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, SOCK_BUF)
        except OSError:
            pass


def local_ips():
    ips = set()
    try:
        for r in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(r[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


class Meter:
    """Tracks bytes moved and reports (done, total, speed B/s, current name) at most 10x/second."""

    def __init__(self, total, cb):
        self.total, self.done, self.cb = total, 0, cb
        self.t0 = time.perf_counter()
        self._last, self._win = 0.0, [(self.t0, 0)]

    def add(self, n, name=""):
        self.done += n
        now = time.perf_counter()
        if self.cb and (now - self._last >= 0.1 or self.done >= self.total):
            self._last = now
            self._win.append((now, self.done))
            while len(self._win) > 1 and now - self._win[0][0] > 1.5:
                self._win.pop(0)
            dt = now - self._win[0][0]
            speed = (self.done - self._win[0][1]) / dt if dt > 0 else 0
            self.cb(self.done, self.total, speed, name)

    def elapsed(self):
        return time.perf_counter() - self.t0


BAD_CHARS = re.compile(r'[<>:"|?*\\\x00-\x1f]')


def safe_parts(rel):
    """Validate a path received from the network (blocks '..', absolute paths, drive letters)."""
    if not isinstance(rel, str) or not rel:
        raise TransferError("invalid path in transfer")
    p = posixpath.normpath(rel)
    if p.startswith("/") or p in (".", "..") or p.startswith("../"):
        raise TransferError(f"unsafe path rejected: {rel!r}")
    parts = p.split("/")
    if any(BAD_CHARS.search(x) or x in ("", ".", "..") for x in parts):
        raise TransferError(f"unsafe path rejected: {rel!r}")
    return parts


def unique_name(base, name):
    cand, (root, ext), i = name, os.path.splitext(name), 1
    while os.path.exists(os.path.join(base, cand)):
        cand = f"{root} ({i}){ext}"
        i += 1
    return cand


# ----------------------------------------------------------------------------- discovery
class Beacon(threading.Thread):
    """Receiver side: announce this PC on every interface."""

    def __init__(self, name, port):
        super().__init__(daemon=True)
        self.msg = json.dumps({"app": APP, "name": name, "port": port}).encode()
        self.stop_evt = threading.Event()

    def run(self):
        while not self.stop_evt.is_set():
            for ip in local_ips():
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.bind((ip, 0))
                    s.sendto(self.msg, ("255.255.255.255", DISC_PORT))
                    s.close()
                except OSError:
                    pass
            self.stop_evt.wait(1.0)


class DiscoveryListener(threading.Thread):
    """Sender side: listen for receivers. on_found(name, ip, port)."""

    def __init__(self, on_found, on_error=None, port=DISC_PORT):
        super().__init__(daemon=True)
        self.on_found, self.on_error, self.port = on_found, on_error, port
        self.stop_evt = threading.Event()

    def run(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", self.port))
            s.settimeout(1.0)
        except OSError as e:
            if self.on_error:
                self.on_error(f"auto-detect unavailable ({e}); type the IP manually")
            return
        while not self.stop_evt.is_set():
            try:
                data, addr = s.recvfrom(2048)
                m = json.loads(data.decode())
                if m.get("app") == APP:
                    self.on_found(m.get("name", "?"), addr[0], int(m.get("port", TCP_PORT)))
            except socket.timeout:
                continue
            except (OSError, ValueError):
                continue


# ----------------------------------------------------------------------------- receiver
class ReceiverServer:
    def __init__(self, save_dir, port=TCP_PORT, name=None, announce=True,
                 on_log=None, on_progress=None, on_done=None):
        self.save_dir, self.port = save_dir, port
        self.name = name or socket.gethostname()
        self.announce = announce
        self.log = on_log or (lambda m: None)
        self.on_progress = on_progress
        self.on_done = on_done or (lambda ok, msg, stats: None)
        self.stop_evt, self.srv, self.beacon = threading.Event(), None, None

    def start(self):
        os.makedirs(self.save_dir, exist_ok=True)
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("0.0.0.0", self.port))      # raises OSError if the port is taken
        self.srv.listen(5)
        self.srv.settimeout(0.5)
        threading.Thread(target=self._accept, daemon=True).start()
        if self.announce:
            self.beacon = Beacon(self.name, self.port)
            self.beacon.start()

    def stop(self):
        self.stop_evt.set()
        if self.beacon:
            self.beacon.stop_evt.set()
        if self.srv:
            self.srv.close()

    def _accept(self):
        while not self.stop_evt.is_set():
            try:
                conn, addr = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, conn, addr):
        partial = []
        try:
            conn.settimeout(30)
            tune(conn)
            hdr = recv_msg(conn)
            if hdr.get("app") != APP:
                raise TransferError("not a LANShare sender")
            files, dirs, total = hdr["files"], hdr.get("dirs", []), int(hdr["total"])
            if total != sum(int(f["size"]) for f in files):
                raise TransferError("header size mismatch")
            self.log(f"Incoming from {hdr.get('name', addr[0])} ({addr[0]}): "
                     f"{len(files)} file(s), {human_bytes(total)}")
            free = shutil.disk_usage(self.save_dir).free
            if total > free:
                send_msg(conn, {"accept": False, "error":
                         f"receiver has not enough disk space ({human_bytes(total)} needed, "
                         f"{human_bytes(free)} free)"})
                raise TransferError("not enough disk space")
            send_msg(conn, {"accept": True})

            tops = {}

            def target(rel):
                parts = safe_parts(rel)
                if parts[0] not in tops:
                    tops[parts[0]] = unique_name(self.save_dir, parts[0])   # never overwrite
                return os.path.join(self.save_dir, tops[parts[0]], *parts[1:])

            for d in dirs:
                os.makedirs(target(d), exist_ok=True)
            meter = Meter(total, self.on_progress)
            for fi in files:
                dest, size = target(fi["path"]), int(fi["size"])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                part = dest + ".part"
                partial.append(part)
                h, left = hashlib.sha256(), size
                with open(part, "wb") as out:
                    while left:
                        c = conn.recv(min(CHUNK, left))
                        if not c:
                            raise ConnectionError("sender disconnected mid-transfer")
                        out.write(c)
                        h.update(c)
                        left -= len(c)
                        meter.add(len(c), fi["path"])
                if recv_exact(conn, 32) != h.digest():
                    raise TransferError(f"checksum mismatch for {fi['path']}")
                os.replace(part, dest)
                partial.remove(part)
                meter.add(0, fi["path"])
            send_msg(conn, {"ok": True})
            secs = max(meter.elapsed(), 1e-6)
            stats = {"files": len(files), "bytes": total, "seconds": secs, "avg_speed": total / secs}
            msg = (f"Received {len(files)} file(s), {human_bytes(total)} in {secs:.1f}s "
                   f"(avg {human_speed(total / secs)}) -> {self.save_dir}")
            self.log(msg)
            self.on_done(True, msg, stats)
        except (OSError, TransferError, KeyError, ValueError, TypeError) as e:
            for p in partial:
                try:
                    os.remove(p)
                except OSError:
                    pass
            try:
                send_msg(conn, {"ok": False, "error": str(e)})
            except OSError:
                pass
            self.log(f"Transfer failed: {e}")
            self.on_done(False, str(e), {})
        finally:
            conn.close()


# ----------------------------------------------------------------------------- sender
def collect(paths):
    """Expand files/folders into (abs_path, rel_path, size) + list of directories (keeps empty folders)."""
    items, dirs = [], []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isfile(p):
            items.append((p, os.path.basename(p), os.path.getsize(p)))
        elif os.path.isdir(p):
            base = os.path.dirname(p)
            for root, dnames, fnames in os.walk(p):
                dirs.append(os.path.relpath(root, base).replace(os.sep, "/"))
                for fn in sorted(fnames):
                    ap = os.path.join(root, fn)
                    if os.path.isfile(ap):
                        items.append((ap, os.path.relpath(ap, base).replace(os.sep, "/"), os.path.getsize(ap)))
        else:
            raise TransferError(f"not found: {p}")
    return items, dirs


def send(host, port, paths, on_log=None, on_progress=None, cancel_evt=None):
    """Send files/folders to a receiver. Returns stats dict, raises TransferError on failure."""
    log = on_log or (lambda m: None)
    items, dirs = collect(paths)
    if not items and not dirs:
        raise TransferError("nothing to send")
    total = sum(i[2] for i in items)
    log(f"Preparing {len(items)} file(s), {human_bytes(total)}")
    try:
        s = socket.create_connection((host, port), timeout=5)
    except OSError as e:
        raise TransferError(f"cannot reach {host}:{port} - is the receiver running and the cable/Wi-Fi "
                            f"connected? ({e})")
    try:
        s.settimeout(30)
        tune(s)
        send_msg(s, {"app": APP, "name": socket.gethostname(), "dirs": dirs, "total": total,
                     "files": [{"path": r, "size": z} for _, r, z in items]})
        r = recv_msg(s)
        if not r.get("accept"):
            raise TransferError(r.get("error", "receiver refused the transfer"))
        log(f"Connected to {host}:{port} - sending...")
        meter = Meter(total, on_progress)
        for ap, rel, size in items:
            h, sent = hashlib.sha256(), 0
            with open(ap, "rb") as f:
                while True:
                    if cancel_evt is not None and cancel_evt.is_set():
                        raise TransferError("cancelled by user")
                    b = f.read(CHUNK)
                    if not b:
                        break
                    s.sendall(b)
                    h.update(b)
                    sent += len(b)
                    meter.add(len(b), rel)
            if sent != size:
                raise TransferError(f"{rel} changed while sending")
            s.sendall(h.digest())
            meter.add(0, rel)
        r = recv_msg(s)
        if not r.get("ok"):
            raise TransferError(f"receiver reported: {r.get('error')}")
        secs = max(meter.elapsed(), 1e-6)
        return {"files": len(items), "bytes": total, "seconds": secs, "avg_speed": total / secs}
    except (OSError, ValueError) as e:
        raise TransferError(f"connection problem: {e}")
    finally:
        s.close()


# ----------------------------------------------------------------------------- CLI (no GUI needed)
def _cli():
    ap = argparse.ArgumentParser(description="LANShare command line")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("receive")
    r.add_argument("--dir", default=os.path.expanduser("~/LANShare_Received"))
    r.add_argument("--port", type=int, default=TCP_PORT)
    s = sub.add_parser("send")
    s.add_argument("host")
    s.add_argument("paths", nargs="+")
    s.add_argument("--port", type=int, default=TCP_PORT)
    sub.add_parser("scan")
    a = ap.parse_args()

    def prog(d, t, sp, name):
        print(f"\r{100 * d / max(t, 1):5.1f}%  {human_speed(sp):26} {name[:40]:40}", end="", flush=True)

    if a.cmd == "receive":
        srv = ReceiverServer(a.dir, a.port, on_log=print, on_progress=prog)
        srv.start()
        print(f"Receiving into {a.dir} on port {a.port} (Ctrl+C to stop). My IPs: {local_ips()}")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            srv.stop()
    elif a.cmd == "send":
        try:
            st = send(a.host, a.port, a.paths, on_log=print, on_progress=prog)
            print(f"\nDone: {st['files']} file(s), {human_bytes(st['bytes'])}, "
                  f"avg {human_speed(st['avg_speed'])}")
        except TransferError as e:
            sys.exit(f"\nFAILED: {e}")
    else:
        seen = {}
        lst = DiscoveryListener(lambda n, ip, p: seen.setdefault(ip, print(f"found {n} at {ip}:{p}")))
        lst.start()
        time.sleep(5)
        print("done" if seen else "no receivers found")


if __name__ == "__main__":
    _cli()
