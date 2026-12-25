# EYEPLUS / YCC365 Plus (Augentix HC1703L, fw 57.0.0.0308) — локальный рут и панель без облака

Инструкция по получению root на камере EYEPLUS_DEV / YCC365 Plus (та же платформа, что и AJ HC1703L) без SD-карты, по сети, и по установке автономной панели управления, которая живёт на самой камере и работает при выключенном ПК.

Проверено на камере: ONVIF `EYEPLUS / EYEPLUS_DEV`, прошивка `57.0.0.0308`, платформа Augentix HC1703, Linux 3.18.31, 64 МБ RAM, 6 разделов NOR-флеша.
IP в примерах: камера `192.168.1.125`, ПК `192.168.1.123`. Подставь свои.

> ⚠️ **Запись во флеш (`/bak`, `/dev/mtd*`, `firmware.bin`) — зона риска.** Ошибка в `boot`/`linux`/`bootenv` превращает камеру в кирпич до UART-программатора. Перед любой записью сними дампы разделов (`dd if=/dev/mtdX of=/tmp/mtdX.bin`) и сохрани их на ПК. Всё, что ниже, кроме шага 4 (установка `camd` в `/bak`), флеш не трогает.

---

## 1. Что за железо

| | |
|---|---|
| SoC | Augentix HC1703_1723_1753_1783s family, ARMv7 Cortex-A7 (CPU part `0xc07`) |
| Ядро | `Linux 3.18.31 #13` (сборка 28 Feb 2024, gcc 4.9.4 Linaro), без SELinux/AppArmor |
| RAM | 64 МБ (свободно ~15 МБ) |
| Флеш | NOR 8 МБ, разделы: `boot` 256K, `bootenv` 64K, `linux` 1536K, `rootfs` 1280K (squashfs ro), `home` 384K (jffs2 rw), `bak` 4672K (jffs2, по умолчанию ro) |
| Прошивка | `57.0.0.0308` (у родственных камер встречается `57.0.2.0`, `57.0.8.0`, `57.1.2.0`) |
| Порты | `80` ONVIF, `554` RTSP (H.265 1080p/640×360), `8001` HTTP/CTP, `6670` debug-консоль |
| Пользователь | всё работает от `uid=0` |

`p2pcam` (`/p2pcam/p2pcam`, ~5.8 МБ, статически собранный ARM-бинарь) держит 80/554/6670/8001, моторы, звук, ISP. Остальные сервисы (telnetd, camd) — отдельные процессы.

---

## 2. Рута даёт CTP/1.0 на порту 8001 (и 554)

`p2pcam` поднимает на `:8001` (и на том же диспетчере `:554`) текстовый протокол **CTP/1.0**. В нём есть команда `exec`, которая без всякой авторизации передаёт тело запроса в `popen(cmd, "r")` — от `root`.

Формат запроса:

```
CMD exec CTP/1.0\r\nContent-Length: N\r\n\r\n<shell-команда>
```

Пример на Python:

```python
import socket, struct

CAM = "192.168.1.125"

def ctp_exec(cmd, timeout=10.0):
    body = ("{ %s ; } 2>&1 ; echo __END__\n" % cmd).encode()
    head = ("CMD exec CTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(body)).encode()
    s = socket.create_connection((CAM, 8001), timeout=3)
    s.sendall(head + body)
    s.settimeout(timeout); buf = b""
    try:
        while b"__END__" not in buf:
            z = s.recv(65536)
            if not z: break
            buf += z
    except socket.timeout:
        pass
    s.close()
    return buf.split(b"\r\n\r\n", 1)[-1].split(b"__END__")[0].decode("utf-8", "replace")

print(ctp_exec("id"))   # uid=0(root) gid=0(root)
```

- `cmd_exec_handler` находится в `p2pcam`; протокол разбирается в `CtpThread` (общий диспетчер HTTP/CTP/RTSP).
- Работает и по `:554` — `p2pcam` принимает там HTTP/CGI и CTP на том же диспетчере.
- Это **штатная функция прошивки** (не патч): переживает перезагрузку, флеш не меняет.
- В прошивке также есть `:8001` CGI (`/snapshot`, `/whitelight`, `/ircut`, `/ptzctrl`, `/playaudio`, …) и debug-консоль `:6670` (`[u32 BE len][u32 BE cmd][u32 BE arg]`, команды 2 — task table, 3 — semaphore dump, 5 — redirectionOutput, 13 — TOOLCMD_TELNETD с MD5-токеном от MAC). Для рута ничего из этого не нужно.
- После рута удобно поднять `telnetd -l /bin/sh` на отдельном порту (например 2324): он живёт отдельным процессом и **не блокируется**, когда `p2pcam` занят проигрыванием звука:

```sh
/usr/sbin/telnetd -l /bin/sh -p 2324
```

Локальный хелпер для команд — [`camroot.py`](camroot.py):

```
py -3.13 camroot.py status
py -3.13 camroot.py exec "id; ps"
py -3.13 camroot.py telnetd 2324
py -3.13 camroot.py shell 2324
```

---

## 3. Что открывает рут

`uid=0`, `CapEff = CapBnd = 0x3fffffffff` (полный набор capability), без LSM. Доступно:

- **Моторы PTZ**: `/dev/ptz` — `ioctl(0x81)` = диапазон `{maxx, maxy, ...}`, `ioctl(0x82)` = текущая позиция `{x, y}`, `ioctl(0x83)` = goto `{x, y, 0, 0}`. Вендорский `/bin/ptz_test`: 1 left, 2 right, 3 up, 4 down, 5 up-left, 6 up-right, 7 down-left, 8 down-right, 9 zoom-in, a zoom-out, b/c/d пресеты, e cruise, f auto scan, g speed, p pos, r reset, t debug.
- **Звук**: `/dev/snd/pcmC0D0p` (динамик), `pcmC0D0c` (микрофон), `amixer -c 0` (`Gain(Out)` — громкость динамика). Формат голосовых файлов: WAV A-law 8 кГц моно.
- **GPIO/оптика**: `/dev/gio` (`gio`), `devmem` для регистров SoC; IR-cut, ИК-подсветка, прожектор, LED.
- **Видео**: `/dev/vbs`, сенсор/ISP (`/tmp/sensor_*.ini`), RTSP `:554/0/av0` (1920×1080 H.265) и `/0/av1` (640×360), `/snapshot` на `:8001`.
- **Флеш**: `/dev/mtd0..5` и `/dev/mtdblock*` — дамп/запись; `bootenv` = bootargs; `rootfs` ro squashfs; `/home` и `/bak` — jffs2.
- **Процессы**: `/proc/<pid>/mem` чтение/запись живого `p2pcam` (флаги, параметры), `ptrace`, `dmesg`, `insmod/rmmod`, `/dev/watchdog`, `/dev/ttyAS0`.
- **Файлы**: `/home/devParam.dat` (WiFi SSID/PSK), `/home/config.cfg` (облачная привязка), `/home/psp.dat` (позиция PTZ), `/home/config.xml`, `/home/extraParam.dat`.
- **Сервисы**: свои бинари в `/bak` + автозапуск через `/bak/custom_init.sh` (вызывается из `/bak/start.sh` на каждом старте).

Ограничения: `rootfs` read-only (squashfs), `/home` 384 КБ, `/bak` ~4.6 МБ (осторожно с местом), RAM 64 МБ, в ядре нет netfilter/AF_PACKET — firewall/блокировка WAN только на роутере.

---

## 4. Автономная панель `camd` (работает без ПК)

`camd` — статический ARM-бинарь (~78 КБ, musl) с встроенной веб-панелью. Слушает `:8088` **на самой камере**: поток MJPEG 640×360 через локальный `:8001/snapshot`, PTZ шагами через `/dev/ptz`, свет/ИК/IR-cut через локальный `:8001` CGI, стоп сирены/песни (флаг в RAM p2pcam + `amixer`), голоса из `/tmp/VOICE` (проигрывание и загрузка WAV), shell-exec от root. ПК после установки не нужен.

Исходники: [`camd/camd.c`](camd/camd.c), [`camd/camd_ui.html`](camd/camd_ui.html), [`camd/gen_ui.py`](camd/gen_ui.py).

### 4.1 Сборка (на ПК, Windows/Linux)

```sh
py -3.13 -m pip install ziglang
cd camd
py -3.13 gen_ui.py          # генерирует ui_embed.h из camd_ui.html
py -3.13 -m ziglang cc -target arm-linux-musleabihf -mcpu=cortex_a7 -Os -s -static -o camd camd.c
```

### 4.2 Установка на камеру

Раздай `camd` по HTTP с ПК (например, положи в `camweb/uploads/camd` и используй ПК-панель из шага 5, `GET /dl/camd`), затем на камере от root:

```sh
# 1) бэкап штатного custom_init.sh
cp /bak/custom_init.sh /home/custom_init.sh.bak 2>/dev/null || true

# 2) положить бинарь в /bak
mount -o rw,remount /bak
mkdir -p /bak/camweb
/bin/httpclt getfile http://192.168.1.123:8088/dl/camd /bak/camweb/camd
chmod +x /bak/camweb/camd

# 3) прописать автозапуск в /bak/custom_init.sh (пример — camd/custom_init.sh.example)
#    в конец файла:
#    (/bak/camweb/camd >/dev/null 2>&1 </dev/null &)
#    проще залить готовый файл:
/bin/httpclt getfile http://192.168.1.123:8088/dl/custom_init.sh /tmp/ci.new
cat /tmp/ci.new > /bak/custom_init.sh
chmod +x /bak/custom_init.sh
sh -n /bak/custom_init.sh && echo SYNTAX_OK
sync
mount -o ro,remount /bak

# 4) запустить без перезагрузки
(/bak/camweb/camd >/dev/null 2>&1 </dev/null &)
```

После перезагрузки `camd` поднимается сам из `/bak/custom_init.sh`. Панель: **`http://192.168.1.125:8088`**.

Особенности `camd`:

- при старте глушит динамик (`Gain(Out)=0`) — штатный приветственный/аварийный звук при загрузке не орёт; запуск голоса из панели сам возвращает звук;
- PTZ: одно нажатие = шаг через `/dev/ptz` (`0x83`): влево/вправо ±48 шагов (диапазон 510), вверх/вниз ±12 (диапазон 95), диагонали — оба; `СТОП` — `ptz_test 0`; Zoom/Автоскан — `ptz_test`;
- стоп звука: запись `0` в 4-байтовый флаг активного аудио `p2pcam` в `/proc/<pid>/mem` (см. раздел 6) + `amixer -c 0 sset 'Gain(Out)' 0`;
- голоса: список `/tmp/VOICE/*.wav`, проигрывание через `/playaudio?file=/tmp/VOICE/<name>`, загрузка WAV (RIFF, до 4 МБ) в `/tmp/VOICE`.

### API `camd` (`:8088`)

| Запрос | Что делает |
|---|---|
| `GET /` | веб-панель |
| `GET /api/status` | `{"online":true,"where":"camera","fw":"...","ip":"..."}` |
| `GET /api/snapshot` | JPEG 640×360 (через `:8001/snapshot`) |
| `GET /api/stream` | MJPEG multipart |
| `GET /api/ptz?act=N` | 0 стоп, 1 вверх, 2 вниз, 3 влево, 4 ↖, 5 ↙, 6 вправо, 7 ↗, 8 ↘, 9 zoom+, 10 zoom−, 11 автоскан, 12 cruise; для 1..8 — шаг и ответ `x=..->.. y=..->..` |
| `GET /api/audio?action=stop\|mute\|unmute\|status` | стоп песни/сирены, mute/unmute динамика, статус |
| `GET /api/cgi?path=%2Fwhitelight%3Fmode%3Don` | проксирует CGI на локальный `:8001` (`whitelight`, `ircut`, `irctrl`, `redinfra`, `buleled`, `reloadcfg`, `ptzposition`, …) |
| `GET /api/voice/list` | JSON-список `/tmp/VOICE/*.wav` |
| `GET /api/voice/play?file=NAME.wav` | проиграть файл (асинхронно) |
| `POST /api/voice/upload?name=NAME.wav` | тело = WAV-байты (RIFF) → `/tmp/VOICE/NAME.wav` |
| `GET /api/exec?cmd=...`, `POST /api/exec` (тело = команда) | `/bin/sh -c` от root, ответ — stdout+stderr |

---

## 5. ПК-панель `camweb` (расширенные функции, когда ПК включён)

[`camweb/server.py`](camweb/server.py) + [`camweb/ui.html`](camweb/ui.html) — Python 3.13, только stdlib, плюс `ffmpeg` в PATH. Слушает `0.0.0.0:8088` (ПК: `192.168.1.123:8088`), биндит исходящие сокеты к LAN-IP (`CAMWEB_SRC`), чтобы VPN-интерфейс с маршрутом `128.0.0.0/1` не перехватывал трафик к камере.

Что есть, чего нет в `camd`:

- качество потока: `360p` (`/snapshot`), `720p` и `1080p` — RTSP `:554/0/av0` → ffmpeg → MJPEG (`/api/quality`);
- загрузка MP3/WAV/M4A/OGG/FLAC/AAC: ffmpeg конвертирует в WAV A-law 8 кГц моно → камера скачивает сама (`/bin/httpclt getfile` из `/dl/<token>.wav`) → `/tmp/VOICE/<name>.wav`;
- банк песен `camweb/voicebank/`: копия загруженных треков на ПК; после перезагрузки камеры сервер сам заливает их обратно в `/tmp/VOICE` (если ПК включён); песню, уже лежащую на камере, можно подтянуть в банк через `httpclt multi` (`POST /api/bank/fromcam`, chunked multipart);
- root-консоль: WebSocket `/api/ws` → постоянная telnet-сессия к `telnetd :2324` (`stty -echo`, свой `PS1`, маркер) — не блокируется, пока `p2pcam` играет звук;
- PTZ `/api/ptz` проксируется в `camd` (единая логика шагов);
- `/api/audio` (stop/mute/unmute/status) — стоп-флаг p2pcam + `amixer`.

Запуск:

```
cd camweb
py -3.13 -u server.py
```

Файл `camweb/stop_flag.txt` содержит адрес флага активного аудио для прошивки `57.0.0.0308` (`0x5bc43c`). Для `57.1.2.0` — `0x40c00c` (проверяется по своему `p2pcam`).

---

## 6. Звук, сирена и стоп проигрывания

`/playaudio?file=/tmp/VOICE/<file>.wav` на `:8001` синхронный: пока файл играет, HTTP/CTP-поток `p2pcam` занят и не отвечает на другие запросы `:8001`. Поэтому:

- стоп и mute идут через отдельный канал (`telnetd :2324` / `camd` на камере), а не через `:8001`;
- `p2pcam` держит в RAM флаг «идёт проигрывание»: 4 байта (uint32 LE, 1 = играет). В цикле воспроизведения он проверяется каждый чанк; запись `0` обрывает трек. Адреса:
  - прошивка `57.0.0.0308`: `0x5bc43c` (функция-обёртка `0x5d1dc` = `str [0x5bc2f4+0x148], 0`);
  - прошивка `57.1.2.0`: `0x40c00c` (`0x5e104`, база `0x40bec4` + `0x148`).

  Запись из shell:

  ```sh
  PID=$(ps | grep '/p2pcam/p2pcam' | grep -v grep | awk '{print $1}' | head -1)
  dd if=/dev/zero of=/proc/$PID/mem bs=1 seek=$((0x5bc43c)) count=4 conv=notrunc 2>/dev/null
  amixer -c 0 sset 'Gain(Out)' 0
  ```

- `Gain(Out)` (0..73) — громкость динамика в ALSA; `0` = тишина. При загрузке камера сама возвращает `42`, поэтому `camd` глушит динамик при старте; запуск голоса из панели поднимает `42`.
- Формат голосов: WAV **A-law, 8 кГц, моно**. Конвертация MP3 на ПК:
  `ffmpeg -i in.mp3 -t 180 -vn -ac 1 -ar 8000 -c:a pcm_alaw -f wav out.wav`
- Полное удаление звуков с камеры: `rm -f /tmp/VOICE/* /home/alarm.wav`; обнулить `/bak/VOICE.tgz` (иначе после ребута `start.sh` распакует штатные голоса обратно); очистить `camweb/voicebank/`.
- `playAudioFile` при старте выставляет `Gain(Out)` в штатную громкость (42) — если что-то заиграло, глушить нужно после стопа.

---

## 7. PTZ: почему «влево-вправо не работают» и как сделано сейчас

- Диапазон мотора: `x = 0..510` шагов (панорама), `y = 0..95` (наклон). `/bin/ptz_test 1` (left) в непрерывном режиме двигает ~22 шага/с — это ~4% диапазона в секунду, короткое нажатие визуально почти незаметно; наклон (95 шагов) при той же скорости заметен сразу.
- `camd` делает шаги абсолютным goto: читает `ioctl 0x82`, прибавляет ±48 (x) / ±12 (y), пишет `ioctl 0x83` целиком `{x, y, 0, 0}`, ждёт `max(|dx|/30, |dy|/15) + 0.3 c` и только потом закрывает `fd` (если закрыть сразу после ioctl — движение обрывается).
- Скорость из `ptz_test g` выше ~32 шагов/с не поднимается (упирается в драйвер/механику).
- Кнопки в обеих панелях работают по нажатию (шаг за клик), «СТОП» — `ptz_test 0`.

---

## 8. Бэкап флеша

```sh
for n in 0 1 2 3 4 5; do dd if=/dev/mtd$n of=/tmp/mtd$n.bin 2>/dev/null; done
# вытащить на ПК (камера умеет отдавать файлы по HTTP):
/bin/httpclt multi http://192.168.1.123:8088/api/camupload name='mtd0.bin' file=@/tmp/mtd0.bin
# ... так же mtd1.bin .. mtd5.bin; на ПК принять multipart-загрузку (camweb: /api/camupload)
```

Восстановление — только осознанно: `flash_eraseall /dev/mtdN` + `flashcp -v mtdN.bin /dev/mtdN`. Не создавай на камере файл `firmware.bin` (в `/home`, `/tmp`, на карте) — `start.sh`/`p2pcam` воспринимают его как прошивку и запускают `sdc_tool`.

---

## 9. Если что-то пошло не так

| Симптом | Причина / решение |
|---|---|
| `:8001` принимает TCP, но молчит | `p2pcam` занят `playaudio`; зайти через `telnetd :2324` или `camd :8088` (они отдельные процессы), стопнуть звук |
| после ребута пропали свои треки в `/tmp/VOICE` | `/tmp` — tmpfs; при включённом ПК `camweb` синкает `voicebank/`; без ПК залей WAV заново (на флеше 1.4 МБ трек не помещается) |
| `camd` не поднялся после ребута | проверить `sh -n /bak/custom_init.sh`, `ls -l /bak/camweb/camd`, `/tmp` пуст; запустить вручную `(/bak/camweb/camd >/dev/null 2>&1 </dev/null &)` |
| связь с камерой «открыта», но ответов нет | VPN/TUN на ПК с маршрутом `128.0.0.0/1` перехватывает LAN; биндить сокеты к LAN-IP (`CAMWEB_SRC=192.168.1.123`) |
| забыл пароль/сбросил сеть | `/home/devParam.dat` + `wpa_supplicant.conf`; повторная настройка через `:20202/setwifi` или AP-режим (192.168.200.1) |

---

## 10. Файлы

```
README.md                  эта инструкция
camroot.py                 CLI: CTP exec / CMD exec / telnet-шелл
camd/camd.c                автономная панель на камере (C, ARMv7 static)
camd/camd_ui.html          UI camd (встраивается в бинарь)
camd/gen_ui.py             генератор ui_embed.h
camd/custom_init.sh.example  пример хука автозапуска для /bak/custom_init.sh
camweb/server.py           ПК-сервер (stdlib Python 3.13)
camweb/ui.html             UI ПК-панели (HD/Full, MP3, банк песен, WebSocket-консоль)
camweb/stop_flag.txt       адрес флага аудио для 57.0.0.0308 (0x5bc43c)
camweb/README.md           краткое описание ПК-панели
```

## Благодарности / источники

- [jphein/eyeplus-icam365-camera](https://github.com/jphein/eyeplus-icam365-camera) — ONVIF/CGI/CTP-строки этой прошивки, `docs/root-access.md`, `docs/audio-media.md` (CTP/1.0 `exec`, `writefile`, `readfile`).
- [Moeblack/icam365-camera-hacks](https://github.com/Moeblack/icam365-camera-hacks) — протоколы семейства iCam365/Closeli/Tange365.
- [Jalecom/AJ_HC1703L_Teardown](https://github.com/Jalecom/AJ_HC1703L_Teardown), [bucagdas/hc1703l-plus](https://github.com/bucagdas/hc1703l-plus) — HC1703L: `/dev/ptz` ioctl, `ptz_test`, `devParam.dat`, сборка ARM-бинарей `zig cc`.
