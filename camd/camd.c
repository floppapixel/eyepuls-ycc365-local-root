// camd.c - standalone control panel for EYEPLUS_DEV / HC1703L camera (ARMv7, musl static, zig cc)
// Serves the panel on :8088 from the camera itself: MJPEG stream (local :8001 /snapshot), PTZ (ptz_test),
// lights (local :8001 CGI), siren/stop (p2pcam RAM flag + amixer), voice, shell exec. No PC required.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "ui_embed.h"

#define CAM_HTTP_PORT 8001
#define LISTEN_PORT   8088
#define STOP_FLAG_ADDR 0x5bc43cULL   /* p2pcam 57.0.0.0308: audio-play active flag (from the camera's own binary) */

static int send_all(int fd, const void *buf, size_t n) {
    const char *p = buf;
    while (n > 0) {
        ssize_t w = send(fd, p, n, MSG_NOSIGNAL);
        if (w <= 0) return -1;
        p += w; n -= (size_t)w;
    }
    return 0;
}

static void send_str(int fd, const char *s) { send_all(fd, s, strlen(s)); }

static void send_resp(int fd, int code, const char *ctype, const void *body, size_t len) {
    char h[512];
    int n = snprintf(h, sizeof h,
        "HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %zu\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        code, code == 200 ? "OK" : (code == 400 ? "Bad Request" : (code == 404 ? "Not Found" : "Error")),
        ctype, len);
    send_all(fd, h, (size_t)n);
    if (body && len) send_all(fd, body, len);
}

static void send_text(int fd, int code, const char *s) { send_resp(fd, code, "text/plain; charset=utf-8", s, strlen(s)); }
static void send_json(int fd, int code, const char *s) { send_resp(fd, code, "application/json; charset=utf-8", s, strlen(s)); }

static int hexv(int c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static void urldecode(const char *in, char *out, size_t outsz) {
    size_t o = 0;
    for (size_t i = 0; in[i] && o + 1 < outsz; i++) {
        if (in[i] == '%' && in[i + 1] && in[i + 2]) {
            int a = hexv((unsigned char)in[i + 1]), b = hexv((unsigned char)in[i + 2]);
            if (a >= 0 && b >= 0) { out[o++] = (char)((a << 4) | b); i += 2; continue; }
        }
        if (in[i] == '+') { out[o++] = ' '; continue; }
        out[o++] = in[i];
    }
    out[o] = 0;
}

static void urlencode(const char *in, char *out, size_t outsz) {
    static const char *hx = "0123456789ABCDEF";
    size_t o = 0;
    for (const unsigned char *p = (const unsigned char *)in; *p && o + 4 < outsz; p++) {
        if (isalnum(*p) || *p == '-' || *p == '_' || *p == '.' || *p == '~' || *p == '/') out[o++] = (char)*p;
        else { out[o++] = '%'; out[o++] = hx[*p >> 4]; out[o++] = hx[*p & 15]; }
    }
    out[o] = 0;
}

/* query param from "path?k=v&k2=v2" */
static int qparam(const char *target, const char *key, char *out, size_t outsz) {
    const char *q = strchr(target, '?');
    if (!q) return 0;
    q++;
    size_t klen = strlen(key);
    while (*q) {
        const char *amp = strchr(q, '&');
        size_t plen = amp ? (size_t)(amp - q) : strlen(q);
        if (plen > klen && strncmp(q, key, klen) == 0 && q[klen] == '=') {
            char tmp[2048];
            size_t vlen = plen - klen - 1;
            if (vlen >= sizeof tmp) vlen = sizeof tmp - 1;
            memcpy(tmp, q + klen + 1, vlen); tmp[vlen] = 0;
            urldecode(tmp, out, outsz);
            return 1;
        }
        if (!amp) break;
        q = amp + 1;
    }
    return 0;
}

static int tconnect(int port, int timeout_ms) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    struct timeval tv = { timeout_ms / 1000, (timeout_ms % 1000) * 1000 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
    struct sockaddr_in sa;
    memset(&sa, 0, sizeof sa);
    sa.sin_family = AF_INET; sa.sin_port = htons((uint16_t)port);
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(fd, (struct sockaddr *)&sa, sizeof sa) < 0) { close(fd); return -1; }
    return fd;
}

/* GET path from local p2pcam :8001; returns malloc'd body in *out (caller frees), sets *outlen; 0 on success */
static int local_http_get(const char *path, unsigned char **out, size_t *outlen, int timeout_ms) {
    *out = NULL; *outlen = 0;
    int fd = tconnect(CAM_HTTP_PORT, timeout_ms);
    if (fd < 0) return -1;
    char req[1024];
    int n = snprintf(req, sizeof req, "GET %s HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n", path);
    if (n <= 0 || n >= (int)sizeof req || send_all(fd, req, (size_t)n) < 0) { close(fd); return -1; }
    size_t cap = 65536, len = 0;
    unsigned char *buf = malloc(cap);
    if (!buf) { close(fd); return -1; }
    long clen = -1;
    size_t hdr_end = 0;
    int ok = 0;
    for (;;) {
        struct pollfd pfd = { fd, POLLIN, 0 };
        int pr = poll(&pfd, 1, timeout_ms);
        if (pr <= 0) break;
        if (len + 4096 > cap) {
            if (cap > 8 * 1024 * 1024) break;
            cap *= 2;
            unsigned char *nb = realloc(buf, cap);
            if (!nb) break;
            buf = nb;
        }
        ssize_t r = recv(fd, buf + len, cap - len, 0);
        if (r <= 0) break;
        len += (size_t)r;
        if (!hdr_end) {
            for (size_t i = 0; i + 3 < len; i++) {
                if (buf[i] == '\r' && buf[i + 1] == '\n' && buf[i + 2] == '\r' && buf[i + 3] == '\n') { hdr_end = i + 4; break; }
            }
            if (hdr_end) {
                char hdr[4096];
                size_t hl = hdr_end > sizeof hdr - 1 ? sizeof hdr - 1 : hdr_end;
                memcpy(hdr, buf, hl); hdr[hl] = 0;
                const char *cl = NULL;
                for (char *p = hdr; (p = strcasestr(p, "\r\ncontent-length:")); p++) { cl = p + 17; break; }
                if (cl) clen = atol(cl);
            }
        }
        if (hdr_end && clen >= 0 && len >= hdr_end + (size_t)clen) { ok = 1; break; }
        if (hdr_end && clen < 0 && len > hdr_end + 1) {
            /* no content-length: rely on close; keep reading briefly */
        }
    }
    close(fd);
    if (hdr_end && len >= hdr_end) {
        size_t blen = len - hdr_end;
        if (clen >= 0 && (size_t)clen < blen) blen = (size_t)clen;
        /* verify HTTP 200 */
        if (strncmp((char *)buf, "HTTP/1.", 7) == 0) {
            const char *sp = memchr(buf, ' ', hdr_end);
            if (sp && sp + 4 <= (char *)buf + hdr_end && sp[1] == '2') ok = 1;
        }
        unsigned char *body = malloc(blen + 1);
        if (body) {
            memcpy(body, buf + hdr_end, blen);
            body[blen] = 0;
            *out = body; *outlen = blen;
        }
    }
    free(buf);
    return (*out && (ok || hdr_end)) ? 0 : -1;
}

/* run shell command, capture stdout+stderr */
static int run_capture(const char *cmd, char *out, size_t maxsz, int timeout_ms) {
    if (maxsz == 0) return 0;
    out[0] = 0;
    int p[2];
    if (pipe(p) < 0) return 0;
    pid_t pid = fork();
    if (pid < 0) { close(p[0]); close(p[1]); return 0; }
    if (pid == 0) {
        dup2(p[1], 1); dup2(p[1], 2);
        close(p[0]); close(p[1]);
        execl("/bin/sh", "sh", "-c", cmd, (char *)NULL);
        _exit(127);
    }
    close(p[1]);
    size_t len = 0;
    time_t deadline = time(NULL) + (timeout_ms + 999) / 1000;
    while (len + 1 < maxsz) {
        struct pollfd pfd = { p[0], POLLIN, 0 };
        int pr = poll(&pfd, 1, 500);
        if (pr == 0) { if (time(NULL) >= deadline) break; continue; }
        if (pr < 0) break;
        ssize_t r = read(p[0], out + len, maxsz - 1 - len);
        if (r <= 0) break;
        len += (size_t)r;
    }
    close(p[0]);
    out[len] = 0;
    if (time(NULL) >= deadline) kill(pid, SIGKILL);
    int st; waitpid(pid, &st, 0);
    return (int)len;
}

static void spawn_cmd(char *const argv[], const char *outpath) {
    pid_t pid = fork();
    if (pid != 0) return;
    setsid();
    int dn = open("/dev/null", O_RDWR);
    if (dn >= 0) { dup2(dn, 0); if (outpath) { int of = open(outpath, O_WRONLY | O_CREAT | O_APPEND, 0644); if (of >= 0) { dup2(of, 1); dup2(of, 2); close(of); } else { dup2(dn, 1); dup2(dn, 2); } } else { dup2(dn, 1); dup2(dn, 2); } if (dn > 2) close(dn); }
    if (outpath) execl("/bin/sh", "sh", "-c", outpath, (char *)NULL);
    else execv(argv[0], argv);
    _exit(127);
}

static int safe_name(const char *s, int need_wav) {
    if (!s || !*s) return 0;
    size_t n = strlen(s);
    if (n > 80) return 0;
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!(isalnum(c) || c == '_' || c == '.' || c == '-')) return 0;
    }
    if (strstr(s, "..")) return 0;
    if (need_wav && (n < 5 || strcasecmp(s + n - 4, ".wav") != 0)) return 0;
    return 1;
}

static int find_p2pcam_pid(void) {
    DIR *d = opendir("/proc");
    if (!d) return -1;
    struct dirent *de;
    int found = -1;
    while ((de = readdir(d)) != NULL) {
        if (!isdigit((unsigned char)de->d_name[0])) continue;
        char p[64];
        snprintf(p, sizeof p, "/proc/%s/cmdline", de->d_name);
        int fd = open(p, O_RDONLY);
        if (fd < 0) continue;
        char buf[256];
        ssize_t r = read(fd, buf, sizeof buf - 1);
        close(fd);
        if (r <= 0) continue;
        buf[r] = 0;
        if (strstr(buf, "/p2pcam/p2pcam")) { found = atoi(de->d_name); break; }
    }
    closedir(d);
    return found;
}

static int stop_playback(void) {
    int pid = find_p2pcam_pid();
    if (pid <= 0) return -1;
    char p[64];
    snprintf(p, sizeof p, "/proc/%d/mem", pid);
    int fd = open(p, O_RDWR);
    if (fd < 0) return -2;
    uint32_t z = 0;
    ssize_t w = pwrite(fd, &z, 4, (off_t)STOP_FLAG_ADDR);
    close(fd);
    return w == 4 ? 0 : -3;
}

static int amixer_level(void) {
    char buf[1024];
    run_capture("amixer -c 0 sget 'Gain(Out)' 2>/dev/null", buf, sizeof buf, 4000);
    char *p = strstr(buf, "Playback ");
    if (!p) p = strstr(buf, "values=");
    if (!p) return -1;
    p += (p[0] == 'P') ? 9 : 7;
    while (*p == ' ') p++;
    return atoi(p);
}

static void amixer_set(int v) {
    char cmd[160];
    snprintf(cmd, sizeof cmd, "amixer -c 0 sset 'Gain(Out)' %d >/dev/null 2>&1", v);
    run_capture(cmd, (char[8]){0}, 8, 3000);
}

/* Relative step via /dev/ptz: ioctl 0x81 range, 0x82 position, 0x83 go-to position.
   One click = a visible pan/tilt step; the pan range is 510 steps, so the old continuous
   speed (22 steps/s) looked like "left/right does nothing". */
static int ptz_step(int dx, int dy, char *msg, size_t msgsz) {
    int fd = open("/dev/ptz", O_RDWR);
    if (fd < 0) { snprintf(msg, msgsz, "open /dev/ptz failed"); return -1; }
    int r[4] = {0}, p[4] = {0};
    if (ioctl(fd, 0x81, r) < 0 || ioctl(fd, 0x82, p) < 0) {
        close(fd); snprintf(msg, msgsz, "ioctl range/pos failed"); return -1;
    }
    int nx = p[0] + dx, ny = p[1] + dy;
    if (nx < 0) nx = 0;
    if (nx > r[0]) nx = r[0];
    if (ny < 0) ny = 0;
    if (ny > r[1]) ny = r[1];
    if (nx == p[0] && ny == p[1]) { close(fd); snprintf(msg, msgsz, "limit x=%d y=%d", p[0], p[1]); return 0; }
    int q[4] = { nx, ny, 0, 0 };
    int rc = ioctl(fd, 0x83, q);
    close(fd);
    if (rc < 0) { snprintf(msg, msgsz, "ioctl goto failed"); return -1; }
    int msx = abs(nx - p[0]) * 1000 / 30;
    int msy = abs(ny - p[1]) * 1000 / 15;
    int ms = (msx > msy ? msx : msy) + 300;
    if (ms > 6000) ms = 6000;
    struct timespec ts = { ms / 1000, (long)(ms % 1000) * 1000000L };
    nanosleep(&ts, NULL);
    snprintf(msg, msgsz, "x=%d->%d y=%d->%d", p[0], nx, p[1], ny);
    return 0;
}

static void ptz_act(int act, int fd) {
    if (act >= 1 && act <= 8) {
        const int SX = 48, SY = 12;   /* ~9% of pan range, ~13% of tilt range */
        int dx = 0, dy = 0;
        switch (act) {
            case 1: dy = -SY; break;                 /* up */
            case 2: dy = SY; break;                  /* down */
            case 3: dx = -SX; break;                 /* left */
            case 6: dx = SX; break;                  /* right */
            case 4: dx = -SX; dy = -SY; break;       /* up-left */
            case 7: dx = SX; dy = -SY; break;        /* up-right */
            case 5: dx = -SX; dy = SY; break;        /* down-left */
            case 8: dx = SX; dy = SY; break;         /* down-right */
        }
        char msg[160];
        ptz_step(dx, dy, msg, sizeof msg);
        send_text(fd, 200, msg);
        return;
    }
    const char *code = NULL;
    switch (act) {
        case 9: code = "9"; break;   /* zoom in */
        case 10: code = "a"; break;  /* zoom out */
        case 11: code = "f"; break;  /* autoscan */
        case 12: code = "e"; break;  /* cruise */
        case 0: code = "0"; break;   /* stop */
        default: send_text(fd, 400, "bad act"); return;
    }
    pid_t pid = fork();
    if (pid == 0) {
        int dn = open("/dev/null", O_RDWR);
        if (dn >= 0) { dup2(dn, 0); dup2(dn, 1); dup2(dn, 2); if (dn > 2) close(dn); }
        execl("/bin/ptz_test", "ptz_test", code, (char *)NULL);
        _exit(127);
    }
    send_text(fd, 200, "OK");
}

static void voice_list(int fd) {
    char json[16384];
    size_t o = 0;
    o += (size_t)snprintf(json + o, sizeof json - o, "{\"ok\":true,\"files\":[");
    DIR *d = opendir("/tmp/VOICE");
    int first = 1;
    if (d) {
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            if (!safe_name(de->d_name, 1)) continue;
            if (o + strlen(de->d_name) + 8 >= sizeof json) break;
            o += (size_t)snprintf(json + o, sizeof json - o, "%s\"%s\"", first ? "" : ",", de->d_name);
            first = 0;
        }
        closedir(d);
    }
    snprintf(json + o, sizeof json - o, "]}");
    send_json(fd, 200, json);
}

static void voice_play(const char *name, int fd) {
    if (!safe_name(name, 1)) { send_text(fd, 400, "bad file"); return; }
    pid_t pid = fork();
    if (pid == 0) {
        int dn = open("/dev/null", O_RDWR);
        if (dn >= 0) { dup2(dn, 0); dup2(dn, 1); dup2(dn, 2); if (dn > 2) close(dn); }
        amixer_set(42);
        unsigned char *body = NULL; size_t bl = 0;
        char path[256];
        snprintf(path, sizeof path, "/playaudio?file=/tmp/VOICE/%s", name);
        local_http_get(path, &body, &bl, 30000);
        free(body);
        _exit(0);
    }
    send_text(fd, 200, "{\"ok\":true}");
}

static void voice_upload(const char *name, const unsigned char *data, size_t len, int fd) {
    if (!safe_name(name, 1)) { send_text(fd, 400, "bad name"); return; }
    if (len < 44 || len > 4 * 1024 * 1024 || memcmp(data, "RIFF", 4) != 0) { send_text(fd, 400, "not a RIFF/WAV or size>4MB"); return; }
    mkdir("/tmp/VOICE", 0777);
    char p[256];
    snprintf(p, sizeof p, "/tmp/VOICE/%s", name);
    int f = open(p, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (f < 0) { send_text(fd, 500, "write failed"); return; }
    size_t w = 0;
    while (w < len) { ssize_t z = write(f, data + w, len - w); if (z <= 0) break; w += (size_t)z; }
    close(f);
    char r[256];
    snprintf(r, sizeof r, "{\"ok\":true,\"name\":\"%s\",\"size\":%zu}", name, w);
    send_text(fd, 200, r);
}

static void audio_api(const char *target, int fd) {
    char act[32] = "";
    qparam(target, "action", act, sizeof act);
    if (strcmp(act, "stop") == 0) {
        int r = stop_playback();
        amixer_set(0);
        char j[256];
        snprintf(j, sizeof j, "{\"ok\":true,\"action\":\"stop\",\"mute\":true,\"stop_rc\":%d}", r);
        send_json(fd, 200, j);
        return;
    }
    if (strcmp(act, "mute") == 0) { amixer_set(0); send_json(fd, 200, "{\"ok\":true,\"muted\":true,\"level\":0}"); return; }
    if (strcmp(act, "unmute") == 0) { amixer_set(42); send_json(fd, 200, "{\"ok\":true,\"muted\":false,\"level\":42}"); return; }
    if (strcmp(act, "status") == 0 || !*act) {
        int lvl = amixer_level();
        char j[128];
        snprintf(j, sizeof j, "{\"ok\":true,\"muted\":%s,\"level\":%d}", lvl == 0 ? "true" : "false", lvl);
        send_json(fd, 200, j);
        return;
    }
    send_text(fd, 400, "action must be mute|unmute|stop|status");
}

static void mjpeg_stream(int fd) {
    send_str(fd, "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-store\r\nPragma: no-cache\r\nConnection: close\r\n\r\n");
    for (;;) {
        unsigned char *body = NULL; size_t len = 0;
        if (local_http_get("/snapshot", &body, &len, 3000) == 0 && len > 500) {
            char h[160];
            int n = snprintf(h, sizeof h, "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %zu\r\n\r\n", len);
            if (send_all(fd, h, (size_t)n) < 0 || send_all(fd, body, len) < 0 || send_all(fd, "\r\n", 2) < 0) { free(body); break; }
            free(body);
        } else {
            free(body);
            if (send_all(fd, "--frame\r\n\r\n", 12) < 0) break;
        }
        struct timespec ts = { 0, 90 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
}

static void handle_client(int fd) {
    char req[16384];
    size_t len = 0;
    while (len + 1 < sizeof req) {
        ssize_t r = recv(fd, req + len, sizeof req - 1 - len, 0);
        if (r <= 0) { close(fd); return; }
        len += (size_t)r;
        if (len >= 4) {
            req[len] = 0;
            if (strstr(req, "\r\n\r\n")) break;
        }
    }
    req[len] = 0;
    char method[16] = "", target[4096] = "";
    if (sscanf(req, "%15s %4095s", method, target) != 2) { send_text(fd, 400, "bad request"); close(fd); return; }
    char *hdr_end = strstr(req, "\r\n\r\n");
    size_t body_off = hdr_end ? (size_t)(hdr_end - req) + 4 : len;
    long clen = 0;
    {
        char *cl = NULL;
        for (char *p = req; (p = strcasestr(p, "\r\ncontent-length:")); p++) { cl = p + 17; break; }
        if (cl) clen = atol(cl);
    }
    /* read POST body if any (allocate +1 so text handlers can treat it as C string) */
    unsigned char *body = NULL;
    if (clen > 0 && clen < 4 * 1024 * 1024) {
        body = malloc((size_t)clen + 1);
        size_t got = len > body_off ? len - body_off : 0;
        if (got > (size_t)clen) got = (size_t)clen;
        if (body) {
            if (got) memcpy(body, req + body_off, got);
            while (got < (size_t)clen) {
                ssize_t r = recv(fd, body + got, (size_t)clen - got, 0);
                if (r <= 0) break;
                got += (size_t)r;
            }
            body[got] = 0;
            clen = (long)got;
        }
    }

    if (strcmp(method, "GET") == 0 || strcmp(method, "HEAD") == 0) {
        if (strcmp(target, "/") == 0 || strcmp(target, "/index.html") == 0) {
            send_resp(fd, 200, "text/html; charset=utf-8", ui_html, ui_html_len);
        } else if (strcmp(target, "/favicon.ico") == 0) {
            send_resp(fd, 404, "text/plain", "", 0);
        } else if (strcmp(target, "/api/status") == 0) {
            send_json(fd, 200, "{\"online\":true,\"where\":\"camera\",\"fw\":\"57.0.0.0308\",\"ip\":\"192.168.1.125\"}");
        } else if (strncmp(target, "/api/audio", 10) == 0 && (target[10] == 0 || target[10] == '?')) {
            audio_api(target, fd);
        } else if (strncmp(target, "/api/snapshot", 13) == 0) {
            unsigned char *b = NULL; size_t bl = 0;
            if (local_http_get("/snapshot", &b, &bl, 4000) == 0 && bl > 0) { send_resp(fd, 200, "image/jpeg", b, bl); free(b); }
            else { free(b); send_text(fd, 502, "no snapshot"); }
        } else if (strcmp(target, "/api/stream") == 0 || strncmp(target, "/api/stream?", 12) == 0) {
            mjpeg_stream(fd);
        } else if (strncmp(target, "/api/ptz?", 9) == 0 || strcmp(target, "/api/ptz") == 0) {
            char a[16] = "0";
            qparam(target, "act", a, sizeof a);
            ptz_act(atoi(a), fd);
        } else if (strncmp(target, "/api/cgi", 8) == 0) {
            char path[2048] = "";
            if (!qparam(target, "path", path, sizeof path) || path[0] != '/') { send_text(fd, 400, "path required"); }
            else {
                unsigned char *b = NULL; size_t bl = 0;
                if (local_http_get(path, &b, &bl, 8000) == 0) {
                    size_t cl = bl > 4096 ? 4096 : bl;
                    send_resp(fd, 200, "text/plain; charset=latin1", b, cl);
                    free(b);
                } else { free(b); send_text(fd, 502, "cgi failed"); }
            }
        } else if (strcmp(target, "/api/voice/list") == 0) {
            voice_list(fd);
        } else if (strncmp(target, "/api/voice/play", 15) == 0) {
            char name[128] = "";
            if (!qparam(target, "file", name, sizeof name)) send_text(fd, 400, "file required");
            else voice_play(name, fd);
        } else if (strncmp(target, "/api/exec", 9) == 0) {
            char cmd[2048] = "";
            qparam(target, "cmd", cmd, sizeof cmd);
            if (!cmd[0]) { send_text(fd, 400, "cmd required"); }
            else {
                char *out = malloc(131072);
                if (out) { run_capture(cmd, out, 131072, 10000); send_resp(fd, 200, "text/plain; charset=utf-8", out, strlen(out)); free(out); }
                else send_text(fd, 500, "oom");
            }
        } else {
            send_text(fd, 404, "not found");
        }
    } else if (strcmp(method, "POST") == 0) {
        if (strncmp(target, "/api/exec", 9) == 0) {
            char *out = malloc(131072);
            if (out && body) { run_capture((char *)body, out, 131072, 10000); send_resp(fd, 200, "text/plain; charset=utf-8", out, strlen(out)); }
            else send_text(fd, 400, "empty cmd");
            free(out);
        } else if (strncmp(target, "/api/voice/upload", 17) == 0) {
            char name[128] = "";
            if (!qparam(target, "name", name, sizeof name)) { send_text(fd, 400, "name required"); }
            else if (!body) send_text(fd, 400, "no body");
            else voice_upload(name, body, (size_t)clen, fd);
        } else if (strncmp(target, "/api/cgi", 8) == 0) {
            /* POST body = raw CGI path */
            if (body && clen > 0) { body[clen] = 0; unsigned char *b = NULL; size_t bl = 0;
                if (local_http_get((char *)body, &b, &bl, 8000) == 0) { send_resp(fd, 200, "text/plain; charset=latin1", b, bl > 4096 ? 4096 : bl); free(b); }
                else { free(b); send_text(fd, 502, "cgi failed"); } }
            else send_text(fd, 400, "path required");
        } else if (strncmp(target, "/api/audio", 10) == 0) {
            audio_api(target, fd);
        } else if (strncmp(target, "/api/ptz", 8) == 0) {
            char a[16] = "0";
            qparam(target, "act", a, sizeof a);
            if (!qparam(target, "act", a, sizeof a) && body && clen > 0) { body[clen] = 0; snprintf(a, sizeof a, "%d", atoi((char *)body)); }
            ptz_act(atoi(a), fd);
        } else {
            send_text(fd, 404, "not found");
        }
    } else {
        send_text(fd, 405, "method not allowed");
    }
    free(body);
    close(fd);
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_IGN);
    mkdir("/tmp/VOICE", 0777);
    /* default-silent boot: once the ALSA control shows up, mute the speaker (boot prompts / alarm siren),
       playback via the UI unmutes automatically */
    if (fork() == 0) {
        setsid();
        int dn = open("/dev/null", O_RDWR);
        if (dn >= 0) { dup2(dn, 0); dup2(dn, 1); dup2(dn, 2); if (dn > 2) close(dn); }
        for (int i = 0; i < 60; i++) {
            if (amixer_level() >= 0) { amixer_set(0); break; }
            sleep(1);
        }
        _exit(0);
    }
    int ls = socket(AF_INET, SOCK_STREAM, 0);
    if (ls < 0) return 1;
    int one = 1;
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in sa;
    memset(&sa, 0, sizeof sa);
    sa.sin_family = AF_INET; sa.sin_port = htons(LISTEN_PORT); sa.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(ls, (struct sockaddr *)&sa, sizeof sa) < 0) return 2;
    if (listen(ls, 32) < 0) return 3;
    for (;;) {
        int c = accept(ls, NULL, NULL);
        if (c < 0) { if (errno == EINTR) continue; usleep(100000); continue; }
        pid_t pid = fork();
        if (pid == 0) { close(ls); handle_client(c); _exit(0); }
        close(c);
    }
}
