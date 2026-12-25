# camweb/server.py - local control panel for EYEPLUS_DEV (192.168.1.125)
# Python 3.13, stdlib only. Bridges CTP/1.0 exec (root), :8001 CGI, :554 RTSP, telnetd shell.
import base64, hashlib, json, os, re, secrets, shutil, socket, struct, subprocess, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

CAM = os.environ.get("CAM_IP", "192.168.1.125")
SRC_IP = os.environ.get("CAMWEB_SRC", "192.168.1.123")  # bind to LAN NIC so a VPN default route can't hijack LAN traffic
WEB_HOST = os.environ.get("CAMWEB_HOST", "0.0.0.0")  # LAN-accessible: http://192.168.1.123:8088 (also 127.0.0.1 locally)
WEB_PORT = int(os.environ.get("CAMWEB_PORT", "8088"))
P_HTTP = 8001
P_TELNET = 2324
HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(HERE, "uploads")
BANK_DIR = os.path.join(HERE, "voicebank")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(BANK_DIR, exist_ok=True)
FFMPEG = shutil.which("ffmpeg")
MARK = "__CTP_END__"
ctp_lock = threading.Lock()
RTSP_MAIN = "rtsp://%s:554/0/av0" % CAM
RTSP_SUB = "rtsp://%s:554/0/av1" % CAM
# stream quality -> ffmpeg transcode settings; None = native /snapshot JPEG (640x360)
QUALITY = {
    "sd":  {"label": "640×360",   "vf": None,           "fps": 0,  "q": 0, "src": "snapshot"},
    "hd":  {"label": "1280×720",  "vf": "scale=1280:720",  "fps": 12, "q": 6, "src": "rtsp av0"},
    "fhd": {"label": "1920×1080", "vf": "scale=1920:1080", "fps": 10, "q": 6, "src": "rtsp av0"},
}

# ---------------------------------------------------------------- raw socket helpers
def _new_sock(timeout):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    if SRC_IP:
        try:
            s.bind((SRC_IP, 0))
        except Exception:
            pass
    return s

def tcp_connect(ip, port, timeout=3.0, tries=1, delay=0.5):
    last = None
    for _ in range(tries):
        try:
            s = _new_sock(timeout)
            s.connect((ip, port))
            return s
        except Exception as e:
            last = e
            try:
                s.close()
            except Exception:
                pass
            time.sleep(delay)
    raise last

def recv_all(s, wait=4.0, limit=400000, stop=None):
    s.settimeout(wait)
    buf = b""
    try:
        while True:
            z = s.recv(65536)
            if not z:
                break
            buf += z
            if stop and stop(buf):
                break
            if len(buf) >= limit:
                break
    except socket.timeout:
        pass
    except (ConnectionResetError, ConnectionAbortedError, OSError):
        pass
    return buf

def cam_get(path, wait=5.0, retries=2):
    """GET a path on camera :8001 (TAS-Tech IPCam / CTP server). Stops as soon as Content-Length bytes arrived."""
    if not path.startswith("/"):
        path = "/" + path
    if "\r" in path or "\n" in path:
        raise ValueError("bad path")
    last = None
    for _ in range(retries):
        try:
            s = tcp_connect(CAM, P_HTTP, timeout=2.5)
            s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % (path, CAM)).encode())
            raw = b""
            s.settimeout(wait)
            deadline = time.time() + wait + 1.0
            try:
                while time.time() < deadline and len(raw) < 2000000:
                    z = s.recv(65536)
                    if not z:
                        break
                    raw += z
                    if b"\r\n\r\n" in raw:
                        head, body = raw.split(b"\r\n\r\n", 1)
                        m = re.search(rb"Content-Length:\s*(\d+)", head, re.I)
                        if m and len(body) >= int(m.group(1)):
                            break
                        if re.match(rb"HTTP/\S+\s+(204|304)", head):
                            break
            except socket.timeout:
                pass
            except (ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            s.close()
            if b"\r\n\r\n" not in raw:
                last = RuntimeError("empty reply from camera :8001")
                continue
            head, body = raw.split(b"\r\n\r\n", 1)
            status_line = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
            m = re.match(r"HTTP/\S+\s+(\d+)", status_line)
            code = int(m.group(1)) if m else 0
            return code, status_line, body
        except Exception as e:
            last = e
            time.sleep(0.5)
    raise last

# ---------------------------------------------------------------- CTP/1.0
def ctp_request(verb, body=b"", wait=6.0, limit=400000):
    head = ("CMD %s CTP/1.0\r\nContent-Length: %d\r\n\r\n" % (verb, len(body))).encode()
    s = tcp_connect(CAM, P_HTTP, timeout=2.0, tries=1, delay=0.3)
    s.sendall(head + body)
    raw = recv_all(s, wait=wait, limit=limit)
    s.close()
    if b"\r\n\r\n" not in raw:
        raise RuntimeError("CTP: empty reply")
    h, b = raw.split(b"\r\n\r\n", 1)
    status = h.split(b"\r\n", 1)[0].decode("latin1", "replace")
    m = re.search(rb"Content-Length:\s*(-?\d+)", h)
    clen = int(m.group(1)) if m else None
    if clen is not None and clen >= 0 and len(b) >= clen:
        b = b[:clen]
    return status, b

def ctp_exec(cmd, wait=10.0, limit=400000):
    """Root shell via CTP/1.0 exec handler (p2pcam -> popen())."""
    payload = ("{ %s ; } 2>&1 ; echo %s\n" % (cmd, MARK)).encode()
    with ctp_lock:
        head = b"CMD exec CTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(payload)
        last = None
        for _ in range(3):
            try:
                s = tcp_connect(CAM, P_HTTP, timeout=3.0)
                s.sendall(head + payload)
                raw = recv_all(s, wait=wait, limit=limit, stop=lambda x: MARK.encode() in x)
                # give the server a moment to finish handing bytes over, then close politely
                s.settimeout(0.3)
                try:
                    while True:
                        z = s.recv(8192)
                        if not z:
                            break
                        raw += z
                except Exception:
                    pass
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                s.close()
                last = None
                break
            except Exception as e:
                last = e
                time.sleep(0.8)
        if last:
            raise last
    if b"\r\n\r\n" not in raw:
        raise RuntimeError("exec: empty reply")
    h, body = raw.split(b"\r\n\r\n", 1)
    i = body.find(MARK.encode())
    if i >= 0:
        body = body[:i]
        # strip the single newline printed before the marker
        if body.endswith(b"\r\n"):
            body = body[:-2]
    return body.decode("utf-8", "replace")

def strip_telnet_iac(b):
    out = bytearray(); i = 0
    while i < len(b):
        if b[i] == 0xFF and i + 1 < len(b):
            c = b[i + 1]
            if c in (0xFB, 0xFC, 0xFD, 0xFE) and i + 2 < len(b):
                i += 3; continue
            if c == 0xFA:
                j = b.find(b"\xff\xf0", i)
                i = len(b) if j < 0 else j + 2
                continue
            i += 2; continue
        out.append(b[i]); i += 1
    return bytes(out)

class TelnetShell:
    """Persistent telnetd(-l /bin/sh) session with echo off + fixed prompt: fast and independent of p2pcam."""
    PROMPT = "@P@ "
    def __init__(self):
        self.lock = threading.Lock()
        self.sock = None

    def _close(self):
        try:
            if self.sock is not None:
                self.sock.close()
        except Exception:
            pass
        self.sock = None

    def _open(self):
        self._close()
        s = _new_sock(2.0)
        s.connect((CAM, P_TELNET))
        s.settimeout(0.15)
        t0 = time.time()
        while time.time() - t0 < 0.3:
            try:
                z = s.recv(4096)
                if not z:
                    break
            except socket.timeout:
                break
            except Exception:
                break
        pb = self.PROMPT.encode()
        s.sendall(b"stty -echo; PS1='" + pb.strip() + b" '\n")
        t0 = time.time()
        buf = b""
        while time.time() - t0 < 0.8:
            try:
                z = s.recv(4096)
                if not z:
                    break
                buf += z
                if pb in buf:
                    break
            except socket.timeout:
                continue
            except Exception:
                break
        self.sock = s

    def run(self, cmd, wait=8.0):
        marker = "M%sZ" % secrets.token_hex(4)
        line = ("{ %s ; } 2>&1 ; echo %s\n" % (cmd, marker)).encode()
        mb = marker.encode()
        pb = self.PROMPT.encode()
        with self.lock:
            last = None
            for _ in range(2):
                try:
                    if self.sock is None:
                        self._open()
                    self.sock.sendall(line)
                    self.sock.settimeout(0.15)
                    buf = b""
                    deadline = time.time() + wait
                    while time.time() < deadline and mb not in buf:
                        try:
                            z = self.sock.recv(8192)
                            if not z:
                                raise ConnectionError("telnet closed")
                            buf += z
                            if len(buf) > 2000000:
                                break
                        except socket.timeout:
                            continue
                    if mb not in buf:
                        raise ConnectionError("telnet marker timeout")
                    txt = strip_telnet_iac(buf).decode("utf-8", "replace")
                    i = txt.find(marker)
                    out = txt[:i]
                    out = re.sub(r"^(?:\s*@P@\s*)+", "", out)
                    return out.strip("\r\n")
                except Exception as e:
                    last = e
                    self._close()
            raise last if last else RuntimeError("telnet shell unavailable")

_shell = TelnetShell()

def root_exec(cmd, wait=8.0):
    """Prefer the persistent telnetd shell (not blocked by p2pcam); fall back to CTP exec."""
    if port_up(P_TELNET, 0.3):
        try:
            return _shell.run(cmd, wait=wait)
        except Exception:
            pass
    return ctp_exec(cmd, wait=wait)

def ensure_telnet():
    if port_up(P_TELNET, 0.3):
        return True
    try:
        ctp_exec("(/usr/sbin/telnetd -l /bin/sh -p %d </dev/null >/dev/null 2>&1 &) ; sleep 1 ; echo started" % P_TELNET, wait=6.0)
    except Exception:
        return False
    return port_up(P_TELNET, 0.5)

def ctp_cfgsvr():
    st, b = ctp_request("cfgsvr", wait=4.0)
    out = {}
    for line in b.decode("latin1", "replace").splitlines():
        line = line.strip()
        if line.startswith("-") and " " in line:
            k, v = line[1:].split(" ", 1)
            out[k.strip()] = v.strip()
    return st, out

# ---------------------------------------------------------------- status cache
_status_lock = threading.Lock()
_status_cache = {"t": 0.0, "data": None}

def port_up(port, t=0.35):
    try:
        s = tcp_connect(CAM, port, timeout=t)
        s.close()
        return True
    except Exception:
        return False

def get_status(force=False):
    now = time.time()
    with _status_lock:
        if not force and _status_cache["data"] is not None and now - _status_cache["t"] < 2.0:
            return _status_cache["data"]
    ports = (80, 554, 6670, 8001, P_TELNET)
    with ThreadPoolExecutor(max_workers=len(ports)) as ex:
        up = list(ex.map(port_up, ports))
    data = {
        "cam": CAM,
        "ports": {str(p): u for p, u in zip(ports, up)},
        "online": False,
        "identity": {},
        "error": None,
    }
    # "online" means the CTP daemon actually answers, not merely that TCP accepts.
    if not data["ports"]["8001"]:
        data["error"] = "8001 unreachable"
    else:
        try:
            st, ident = ctp_cfgsvr()
            data["identity"] = ident
            data["online"] = bool(ident)
        except Exception as e:
            data["error"] = str(e)
    # push persistent voice bank to the camera after boot / periodically
    now2 = time.time()
    if data["online"] and ((not _sync_state["online"]) or (now2 - _sync_state["last"] > 30.0)):
        _sync_state["last"] = now2
        threading.Thread(target=sync_bank, daemon=True).start()
    if data["online"] and not data["ports"].get(str(P_TELNET)):
        if now2 - _sync_state.get("telnet_try", 0.0) > 5.0:
            _sync_state["telnet_try"] = now2
            threading.Thread(target=ensure_telnet, daemon=True).start()
    _sync_state["online"] = data["online"]
    with _status_lock:
        _status_cache.update(t=now, data=data)
    return data

# ---------------------------------------------------------------- frame hub (MJPEG, switchable quality)
class FrameHub:
    def __init__(self):
        self.cv = threading.Condition()
        self.frame = None
        self.seq = 0
        self.clients = 0
        self.interval = 0.11  # ~9 fps max in snapshot mode
        self.thread = None
        self.fps = 0.0
        self.last_t = 0.0
        self.bytes = 0
        self.err = None
        self.mode = "sd"
        self.proc = None
        self._times = []

    def ensure(self):
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

    def set_mode(self, mode):
        if mode not in QUALITY:
            raise ValueError("unknown quality %r" % mode)
        with self.cv:
            changed = (mode != self.mode)
            self.mode = mode
            p = self.proc
            self.cv.notify_all()
        if changed:
            self._times = []
            if p is not None:
                try:
                    p.terminate()
                except Exception:
                    pass
        return mode

    def _push(self, frame, t0):
        with self.cv:
            self.frame = frame
            self.seq += 1
            self.bytes = len(frame)
            self.last_t = time.time()
            self.err = None
            self._times.append(t0)
            self._times = [x for x in self._times if t0 - x < 3.0]
            if len(self._times) > 1:
                self.fps = (len(self._times) - 1) / max(0.2, self._times[-1] - self._times[0])
            self.cv.notify_all()

    def _loop(self):
        while True:
            with self.cv:
                if self.clients <= 0:
                    self.cv.wait(timeout=1.0)
                    continue
                mode = self.mode
            if mode == "sd":
                self._snapshot_step()
            else:
                self._ffmpeg_loop(mode)

    def _snapshot_step(self):
        t0 = time.time()
        try:
            code, _, body = cam_get("/snapshot", wait=3.0, retries=1)
            if code == 200 and len(body) > 500:
                self._push(body, t0)
            else:
                with self.cv:
                    self.err = "HTTP %s" % code
        except Exception as e:
            with self.cv:
                self.err = str(e)
        dt = time.time() - t0
        time.sleep(max(0.03, self.interval - dt))

    def _ffmpeg_loop(self, mode):
        if not FFMPEG:
            with self.cv:
                self.err = "ffmpeg not found"
            time.sleep(1.0)
            return
        cfg = QUALITY[mode]
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-rtsp_transport", "tcp", "-probesize", "131072", "-analyzeduration", "500000",
               "-i", RTSP_MAIN, "-an", "-vf", cfg["vf"], "-r", str(cfg["fps"]),
               "-c:v", "mjpeg", "-q:v", str(cfg["q"]), "-f", "mjpeg", "pipe:1"]
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception as e:
            with self.cv:
                self.err = "ffmpeg: %s" % e
            time.sleep(1.0)
            return
        with self.cv:
            if self.mode != mode:  # switched while starting
                try:
                    p.terminate()
                except Exception:
                    pass
                return
            self.proc = p
        t0 = time.time()
        buf = b""
        fd = p.stdout.fileno()
        try:
            while True:
                with self.cv:
                    if self.clients <= 0 or self.mode != mode:
                        break
                try:
                    chunk = os.read(fd, 131072)
                except Exception:
                    break
                if not chunk:
                    break
                buf += chunk
                while True:
                    a = buf.find(b"\xff\xd8")
                    if a < 0:
                        buf = buf[-1:]
                        break
                    b = buf.find(b"\xff\xd9", a + 2)
                    if b < 0:
                        if a:
                            buf = buf[a:]
                        break
                    frame = buf[a:b + 2]
                    buf = buf[b + 2:]
                    if len(frame) > 500:
                        self._push(frame, time.time())
        finally:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            with self.cv:
                if self.proc is p:
                    self.proc = None
        # if the mode didn't change, wait a moment and let the outer loop restart ffmpeg
        with self.cv:
            if self.mode == mode and self.clients > 0:
                self.err = "rtsp stream restarting"
        time.sleep(0.4)

hub = FrameHub()

# ---------------------------------------------------------------- speaker mute ("siren off")
_siren_lock = threading.Lock()
_siren_state = {"muted": None, "saved": 42}
LEVEL_RE = re.compile(r":\s*values=(\d+)")

def _amixer_get():
    out = root_exec("amixer -c 0 sget 'Gain(Out)' 2>&1")
    m = re.search(r"Playback\s+(\d+)", out)
    if not m:
        m = re.search(r":\s*values=(\d+)", out)
    return int(m.group(1)) if m else None

def siren_status(force=False):
    with _siren_lock:
        if force or _siren_state["muted"] is None:
            try:
                v = _amixer_get()
                if v is not None:
                    _siren_state["muted"] = (v == 0)
                    if v > 0:
                        _siren_state["saved"] = v
            except Exception:
                pass
        return {"muted": _siren_state["muted"], "level": None if _siren_state["muted"] is None else (0 if _siren_state["muted"] else _siren_state["saved"])}

def siren_set(muted):
    with _siren_lock:
        v = _amixer_get()
        if v is not None and v > 0:
            _siren_state["saved"] = v
        lvl = 0 if muted else int(_siren_state.get("saved") or 42)
        root_exec("amixer -c 0 sset 'Gain(Out)' %d 2>&1" % lvl)
        _siren_state["muted"] = bool(muted)
        return {"muted": bool(muted), "level": lvl}

# ---------------------------------------------------------------- PTZ via vendor ptz_test (one-shot, /dev/ptz)
# UI acts (from index.html): 1 up, 2 down, 3 left, 4 up-left, 5 down-left, 6 right, 7 up-right, 8 down-right,
# 9 zoom+, 10 zoom-, 11 autoscan, 12 cruise. ptz_test menu: 1 left, 2 right, 3 up, 4 down, 5 up-left,
# 6 up-right, 7 down-left, 8 down-right, 9 zoom-in, a zoom-out, e cruise, f scan.
PTZ_CODES = {1: "3", 2: "4", 3: "1", 4: "5", 5: "7", 6: "2", 7: "6", 8: "8",
             0: "0", 9: "9", 10: "a", 11: "f", 12: "e"}

def camd_get(path, wait=8.0, limit=20000):
    """GET from the camera-hosted camd (:8088) - single PTZ step logic lives there."""
    s = tcp_connect(CAM, 8088, timeout=2.0, tries=1)
    s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % (path, CAM)).encode())
    raw = recv_all(s, wait=wait, limit=limit)
    s.close()
    if b"\r\n\r\n" not in raw:
        raise RuntimeError("camd empty reply")
    h, b = raw.split(b"\r\n\r\n", 1)
    return h.split(b"\r\n", 1)[0].decode("latin1", "replace"), b

def ptz_cmd(act):
    try:
        st, b = camd_get("/api/ptz?act=%d" % int(act), wait=8.0)
        if " 200 " in st:
            return b.decode("utf-8", "replace")
    except Exception:
        pass
    code = PTZ_CODES.get(act)
    if code is None:
        raise ValueError("unsupported ptz act %r" % (act,))
    return root_exec("/bin/ptz_test %s >/dev/null 2>&1; echo ok" % code)

# ---------------------------------------------------------------- stop current playback (write 0 to p2pcam's audio-active flag)
STOP_FLAG_ADDR = int(os.environ.get("CAMWEB_STOP_FLAG", "0"))  # set in stop_flag.txt next to server.py when known

def _load_stop_flag():
    global STOP_FLAG_ADDR
    try:
        with open(os.path.join(HERE, "stop_flag.txt")) as f:
            v = f.read().strip()
            if v:
                STOP_FLAG_ADDR = int(v, 0)
    except Exception:
        pass

_load_stop_flag()

def stop_playback():
    if not STOP_FLAG_ADDR:
        raise RuntimeError("stop flag address not configured (stop_flag.txt)")
    out_pid = root_exec("ps | grep '/p2pcam/p2pcam' | grep -v grep | awk '{print $1}' | head -1")
    m = re.search(r"\d+", out_pid)
    if not m:
        raise RuntimeError("p2pcam pid not found")
    pid = int(m.group(0))
    out = root_exec("dd if=/dev/zero of=/proc/%d/mem bs=1 seek=%d count=4 conv=notrunc 2>&1" % (pid, STOP_FLAG_ADDR))
    return {"pid": pid, "addr": STOP_FLAG_ADDR, "out": out.strip()[-200:]}

# ---------------------------------------------------------------- voice bank (songs survive camera reboot)
_bank_lock = threading.Lock()
_sync_state = {"online": False, "last": 0.0}
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+$")
WAV_NAME = re.compile(r"^[A-Za-z0-9_.\-]+\.wav$")

def bank_files():
    try:
        return sorted(f for f in os.listdir(BANK_DIR) if WAV_NAME.match(f))
    except Exception:
        return []

def sync_bank():
    if not _bank_lock.acquire(blocking=False):
        return
    try:
        files = bank_files()
        if not files:
            return
        base = "http://%s:%d/dl/" % (SRC_IP or "127.0.0.1", WEB_PORT)
        parts = []
        for f in files:
            parts.append("[ -s /tmp/VOICE/%s ] || /bin/httpclt getfile %s%s /tmp/VOICE/%s >/dev/null 2>&1" % (f, base, f, f))
        root_exec(" ; ".join(parts), wait=25.0)
    except Exception:
        pass
    finally:
        _bank_lock.release()

def bank_pull(name):
    if not WAV_NAME.match(name):
        return
    if os.path.isfile(os.path.join(BANK_DIR, name)):
        return
    try:
        url = "http://%s:%d/api/bank/fromcam" % (SRC_IP or "127.0.0.1", WEB_PORT)
        root_exec("/bin/httpclt multi %s name='%s' file=@/tmp/VOICE/%s 2>&1" % (url, name, name), wait=30.0)
    except Exception:
        pass

def parse_multipart(ctype, raw):
    """Minimal multipart/form-data parser -> dict field -> (bytes, filename)."""
    out = {}
    m = re.search(r"boundary=\"?([^\";]+)", ctype or "")
    if not m:
        return out
    boundary = m.group(1).strip().encode()
    for part in raw.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        hs = head.decode("latin1", "replace")
        mn = re.search(r'name="([^"]+)"', hs)
        fn = re.search(r'filename="([^"]*)"', hs)
        if mn:
            out[mn.group(1)] = (data, fn.group(1) if fn else None)
    return out

# ---------------------------------------------------------------- HTTP API
def jdump(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "camweb/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", jdump(obj))

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or "0")
        if n <= 0:
            return {}
        if n > 60 * 1024 * 1024:
            raise ValueError("too large")
        raw = self.rfile.read(n)
        return json.loads(raw.decode("utf-8"))

    def _read_body(self):
        """Read request body, supporting Content-Length and Transfer-Encoding: chunked (busybox httpclt)."""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            data = b""
            while len(data) <= 64 * 1024 * 1024:
                line = self.rfile.readline(1024)
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    n = int(line.split(b";")[0], 16)
                except Exception:
                    break
                if n == 0:
                    while True:
                        l = self.rfile.readline(1024)
                        if l in (b"\r\n", b"\n", b""):
                            break
                    break
                chunk = self.rfile.read(n)
                data += chunk
                self.rfile.read(2)  # trailing CRLF
            return data
        n = int(self.headers.get("Content-Length") or "0")
        if n <= 0:
            return b""
        return self.rfile.read(n)

    def _camupload(self, bank=False):
        """Multipart upload coming FROM the camera (busybox httpclt multi ... name=X file=@path)."""
        raw = self._read_body()
        if not raw or len(raw) > 64 * 1024 * 1024:
            return self._json({"ok": False, "error": "bad size"}, 400)
        parts = parse_multipart(self.headers.get("Content-Type"), raw)
        name = ""
        if "name" in parts:
            name = parts["name"][0].decode("utf-8", "replace").strip()
        filebytes = None
        fname = None
        if "file" in parts:
            filebytes, fname = parts["file"]
        if not name and fname:
            name = fname
        name = os.path.basename(name.replace("\\", "/"))
        if bank:
            if not WAV_NAME.match(name):
                return self._json({"ok": False, "error": "bank expects .wav name", "got": name}, 400)
        else:
            if not SAFE_NAME.match(name):
                return self._json({"ok": False, "error": "bad name", "got": name}, 400)
        if filebytes is None or len(filebytes) == 0:
            return self._json({"ok": False, "error": "no file part"}, 400)
        dst = os.path.join(BANK_DIR if bank else UPLOAD_DIR, name)
        with open(dst, "wb") as f:
            f.write(filebytes)
        return self._json({"ok": True, "name": name, "size": len(filebytes), "saved": dst})

    # ---- GET
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(HERE, "ui.html"), "rb") as f:
                    body = f.read()
                return self._send(200, "text/html; charset=utf-8", body)
            if p == "/api/status":
                return self._json(get_status())
            if p == "/api/metrics":
                with hub.cv:
                    d = {"seq": hub.seq, "fps": round(hub.fps, 2), "last_t": hub.last_t,
                         "age": round(time.time() - hub.last_t, 2) if hub.last_t else None,
                         "bytes": hub.bytes, "clients": hub.clients, "err": hub.err}
                return self._json(d)
            if p == "/api/snapshot":
                with hub.cv:
                    fresh = hub.frame if (hub.mode != "sd" and hub.frame and time.time() - hub.last_t < 3.0) else None
                if fresh:
                    return self._send(200, "image/jpeg", fresh)
                code, _, body = cam_get("/snapshot", wait=5.0, retries=2)
                if code != 200:
                    return self._json({"ok": False, "error": "HTTP %s" % code}, 502)
                return self._send(200, "image/jpeg", body)
            if p == "/api/stream":
                return self._stream()
            if p == "/api/quality":
                return self._json({"ok": True, "mode": hub.mode,
                                   "modes": [{"id": k, "label": v["label"], "src": v["src"]} for k, v in QUALITY.items()]})
            if p == "/api/audio":
                return self._json({"ok": True, **siren_status()})
            if p.startswith("/dl/"):
                name = os.path.basename(p[4:])
                fp = None
                if SAFE_NAME.match(name):
                    for d in (UPLOAD_DIR, BANK_DIR):
                        cand = os.path.join(d, name)
                        if os.path.isfile(cand):
                            fp = cand
                            break
                if not fp:
                    return self._json({"ok": False, "error": "not found"}, 404)
                with open(fp, "rb") as f:
                    data = f.read()
                ctype = "audio/wav" if name.lower().endswith(".wav") else "application/octet-stream"
                return self._send(200, ctype, data)
            if p == "/api/cgi":
                qs = parse_qs(u.query)
                path = qs.get("path", ["/"])[0]
                code, line, body = cam_get(path, wait=8.0, retries=1)
                return self._json({"ok": code == 200, "status": code, "line": line,
                                   "body": body[:4096].decode("latin1", "replace")})
            if p == "/api/voice/list":
                out = root_exec("ls -1 /tmp/VOICE 2>/dev/null | head -80")
                return self._json({"ok": True, "files": [x for x in out.splitlines() if x.strip()]})
            if p == "/api/ws":
                return self._ws()
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": str(e), "trace": traceback.format_exc(limit=2)}, 500)

    # ---- POST
    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p in ("/api/camupload", "/api/bank/fromcam"):
                return self._camupload(bank=(p == "/api/bank/fromcam"))
            data = self._read_json()
            if p == "/api/exec":
                cmd = (data.get("cmd") or "").strip()
                if not cmd:
                    return self._json({"ok": False, "error": "empty command"}, 400)
                out = root_exec(cmd)
                return self._json({"ok": True, "out": out})
            if p == "/api/ptz":
                act = data.get("act")
                if not isinstance(act, int) or act not in PTZ_CODES:
                    return self._json({"ok": False, "error": "bad act"}, 400)
                res = ptz_cmd(act)
                return self._json({"ok": True, "act": act, "res": res})
            if p == "/api/quality":
                mode = (data.get("mode") or "").lower()
                if mode not in QUALITY:
                    return self._json({"ok": False, "error": "unknown quality"}, 400)
                hub.ensure()
                hub.set_mode(mode)
                return self._json({"ok": True, "mode": mode, "label": QUALITY[mode]["label"]})
            if p == "/api/audio":
                action = (data.get("action") or "").lower()
                if action not in ("mute", "unmute", "stop"):
                    return self._json({"ok": False, "error": "action must be mute|unmute|stop"}, 400)
                stop_res = None
                stop_err = None
                if action == "stop":
                    try:
                        stop_res = stop_playback()
                    except Exception as e:
                        stop_err = str(e)
                try:
                    res = siren_set(action in ("mute", "stop"))
                except Exception as e:
                    return self._json({"ok": False, "error": str(e), "stop": stop_res, "stop_error": stop_err}, 502)
                return self._json({"ok": True, "action": action, **res, "stop": stop_res, "stop_error": stop_err})
            if p == "/api/cgi":
                path = data.get("path") or "/"
                code, line, body = cam_get(path, wait=8.0, retries=1)
                return self._json({"ok": code == 200, "status": code, "line": line,
                                   "body": body[:4096].decode("latin1", "replace")})
            if p == "/api/voice/play":
                f = os.path.basename((data.get("file") or "").replace("\\", "/"))
                if not re.match(r"^[A-Za-z0-9_.\- ]+\.wav$", f):
                    return self._json({"ok": False, "error": "bad file name"}, 400)
                # playing a song implies sound on: restore speaker if it was muted by the siren button
                unmuted = False
                with _siren_lock:
                    was_muted = bool(_siren_state.get("muted"))
                if was_muted:
                    try:
                        siren_set(False)
                        unmuted = True
                    except Exception:
                        pass
                # keep a copy on the PC so uploaded songs come back after a camera reboot
                if WAV_NAME.match(f) and not os.path.isfile(os.path.join(BANK_DIR, f)):
                    threading.Thread(target=bank_pull, args=(f,), daemon=True).start()
                def _bg():
                    try:
                        cam_get("/playaudio?file=/tmp/VOICE/" + f.replace(" ", "%20"), wait=25.0, retries=1)
                    except Exception:
                        pass
                threading.Thread(target=_bg, daemon=True).start()
                return self._json({"ok": True, "playing": f, "unmuted": unmuted})
            if p == "/api/voice/upload":
                raw = base64.b64decode(data.get("data") or "")
                if not raw or len(raw) > 20 * 1024 * 1024:
                    return self._json({"ok": False, "error": "size 1B..20MB required"}, 400)
                orig = os.path.basename((data.get("name") or "voice").replace("\\", "/"))
                stem = os.path.splitext(orig)[0]
                safe = re.sub(r"[^A-Za-z0-9_.\-]+", "_", stem).strip("._-")[:40]
                if not safe or not re.search(r"[A-Za-z0-9]", safe):
                    safe = "voice_" + time.strftime("%H%M%S")
                outname = safe + ".wav"
                token = secrets.token_hex(6)
                in_path = os.path.join(UPLOAD_DIR, token + ".in")
                wav_path = os.path.join(UPLOAD_DIR, token + ".wav")
                with open(in_path, "wb") as f:
                    f.write(raw)
                try:
                    if FFMPEG:
                        cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", in_path, "-t", "180",
                               "-vn", "-ac", "1", "-ar", "8000", "-c:a", "pcm_alaw", "-f", "wav", wav_path]
                        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                        if r.returncode != 0 or not os.path.isfile(wav_path):
                            return self._json({"ok": False, "error": "ffmpeg: " + r.stderr.decode("utf-8", "replace")[:300]}, 400)
                    else:
                        # no ffmpeg: only accept a ready RIFF/WAV as-is
                        if raw[:4] != b"RIFF":
                            return self._json({"ok": False, "error": "ffmpeg not found; only WAV/RIFF accepted"}, 400)
                        shutil.copyfile(in_path, wav_path)
                    size = os.path.getsize(wav_path)
                    if size <= 44 or size > 4 * 1024 * 1024:
                        return self._json({"ok": False, "error": "converted size %d out of range" % size}, 400)
                    url = "http://%s:%d/dl/%s.wav" % (SRC_IP or "127.0.0.1", WEB_PORT, token)
                    out = root_exec("mkdir -p /tmp/VOICE; rm -f /tmp/VOICE/%s; /bin/httpclt getfile %s /tmp/VOICE/%s 2>&1; ls -l /tmp/VOICE/%s 2>&1" % (outname, url, outname, outname))
                    ok = (outname in out) and (str(size) in out)
                    if not ok:
                        return self._json({"ok": False, "error": "camera download failed", "out": out[-400:]}, 502)
                    try:
                        shutil.copyfile(wav_path, os.path.join(BANK_DIR, outname))
                    except Exception:
                        pass
                    return self._json({"ok": True, "name": outname, "size": size, "out": out.strip()})
                finally:
                    for fp in (in_path, wav_path):
                        try:
                            os.remove(fp)
                        except Exception:
                            pass
            if p == "/api/voice/stop":
                # best effort: stop playback by restarting nothing; simply report
                return self._json({"ok": True})
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": str(e)}, 500)

    # ---- MJPEG
    def _stream(self):
        hub.ensure()
        with hub.cv:
            hub.clients += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            last_seq = -1
            while True:
                with hub.cv:
                    hub.cv.wait_for(lambda: hub.seq != last_seq or hub.clients <= 0, timeout=3.0)
                    frame = hub.frame
                    seq = hub.seq
                if frame is None or seq == last_seq:
                    self.wfile.write(b"--frame\r\n\r\n")
                    self.wfile.flush()
                    continue
                last_seq = seq
                part = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                self.wfile.write(part + frame + b"\r\n")
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with hub.cv:
                hub.clients -= 1
                hub.cv.notify_all()

    # ---- WebSocket bridge -> telnetd (busybox sh)
    def _ws(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or self.headers.get("Upgrade", "").lower() != "websocket":
            return self._json({"ok": False, "error": "websocket only"}, 400)
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        try:
            self.wfile.flush()
        except Exception:
            return
        ws = self.connection
        # ensure telnetd is alive
        tn = None
        for _ in range(2):
            try:
                tn = socket.create_connection((CAM, P_TELNET), timeout=2.5)
                break
            except Exception:
                try:
                    ctp_exec("(/usr/sbin/telnetd -l /bin/sh -p %d </dev/null >/dev/null 2>&1 &) ; sleep 1 ; echo started" % P_TELNET)
                except Exception:
                    pass
                time.sleep(0.5)
        if tn is None:
            ws_send(ws, b"\r\n[camweb] telnetd is not reachable on :%d\r\n" % P_TELNET, 0x1)
            try:
                ws_send(ws, b"", 0x8)
            except Exception:
                pass
            return
        tn.settimeout(None)
        stop = threading.Event()

        def tel_to_ws():
            try:
                pend = b""
                while not stop.is_set():
                    z = tn.recv(4096)
                    if not z:
                        break
                    # strip telnet IAC negotiation for the browser
                    i = 0
                    out = bytearray()
                    while i < len(z):
                        if z[i] == 0xFF and i + 1 < len(z):
                            cmd = z[i + 1]
                            if cmd in (0xFB, 0xFC, 0xFD, 0xFE) and i + 2 < len(z):
                                i += 3
                                continue
                            if cmd == 0xFA:
                                j = z.find(b"\xff\xf0", i)
                                i = len(z) if j < 0 else j + 2
                                continue
                            i += 2
                            continue
                        out.append(z[i])
                        i += 1
                    if out:
                        ws_send(ws, bytes(out), 0x1)
            except Exception:
                pass
            finally:
                stop.set()
                try:
                    ws_send(ws, b"", 0x8)
                except Exception:
                    pass

        t = threading.Thread(target=tel_to_ws, daemon=True)
        t.start()
        # ws -> telnet
        try:
            while not stop.is_set():
                op, payload = ws_recv(ws)
                if op is None:
                    break
                if op == 0x8:
                    break
                if op in (0x1, 0x2):
                    tn.sendall(payload)
                elif op == 0x9:
                    ws_send(ws, payload, 0xA)
        except Exception:
            pass
        finally:
            stop.set()
            try:
                tn.close()
            except Exception:
                pass

def ws_send(sock, payload, opcode=0x1):
    hdr = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126); hdr += struct.pack(">H", n)
    else:
        hdr.append(127); hdr += struct.pack(">Q", n)
    sock.sendall(bytes(hdr) + payload)

def _recvn(sock, n):
    buf = b""
    while len(buf) < n:
        z = sock.recv(n - len(buf))
        if not z:
            return None
        buf += z
    return buf

def ws_recv(sock):
    h = _recvn(sock, 2)
    if not h:
        return None, b""
    b1, b2 = h[0], h[1]
    op = b1 & 0x0F
    masked = b2 & 0x80
    ln = b2 & 0x7F
    if ln == 126:
        e = _recvn(sock, 2)
        if not e: return None, b""
        ln = struct.unpack(">H", e)[0]
    elif ln == 127:
        e = _recvn(sock, 8)
        if not e: return None, b""
        ln = struct.unpack(">Q", e)[0]
    mask = _recvn(sock, 4) if masked else None
    data = _recvn(sock, ln) if ln else b""
    if data is None:
        return None, b""
    if masked and mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return op, data

def main():
    srv = ThreadingHTTPServer((WEB_HOST, WEB_PORT), Handler)
    srv.daemon_threads = True
    print("camweb on http://%s:%d  -> camera %s" % (WEB_HOST, WEB_PORT, CAM), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
