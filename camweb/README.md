# camweb — локальная панель управления EYEPLUS_DEV (192.168.1.125)

Запуск:

```
cd camweb
py -3.13 -u server.py
```

Открыть на ПК: http://127.0.0.1:8088 · с телефона в той же Wi‑Fi: http://192.168.1.123:8088 (или `start.bat`).
Зависимости: Python 3.13 stdlib, ffmpeg в PATH (для HD/Full потока и конвертации MP3).

## Что внутри

- **Живой поток** — MJPEG. Три качества (`/api/quality`, `{"mode":"sd|hd|fhd"}`):
  - `360p · эконом` — нативный `GET :8001/snapshot` (640×360, ~8 fps, без ffmpeg);
  - `720p · HD` — RTSP main `:554/0/av0` → ffmpeg `scale=1280:720`, 12 fps, q 6;
  - `1080p · Full` — `scale=1920:1080`, 10 fps, q 6.
  Первый кадр RTSP после ключевого — через 2–4 с. Снимок `/api/snapshot` в HD/Full отдаёт последний кадр хаба.
- **PTZ** — через вендорский `/bin/ptz_test` (одноразовый режим, ioctl `/dev/ptz`) по root-exec (постоянная telnet-сессия к 2324, ~50 мс). UI-коды: 1 вверх, 2 вниз, 3 влево, 4 ↖, 5 ↙, 6 вправо, 7 ↗, 8 ↘; сервер переводит их в коды меню ptz_test (1 left, 2 right, 3 up, 4 down, 5 up-left, 6 up-right, 7 down-left, 8 down-right). 9 zoom+, 10 zoom−, 11 автоскан, 12 cruise; 0 стоп. Кнопки работают по удержанию, отпускание шлёт `0`. Проверено через `/tmp/ptzpos get` (x 0..510, y 0..95): скорость ~22 шага/с на осях, диагонали двигают ось X.
- **Сирена / динамик** — кнопка «ВЫКЛЮЧИТЬ СИРЕНУ» (`POST /api/audio {"action":"stop"}`): пишет 0 в флаг `[0x5bc43c]` процесса p2pcam через `/proc/<pid>/mem` (мгновенно выводит цикл `playaudio`) + аппаратный mute `amixer -c 0 sset 'Gain(Out)' 0`. Важно: во время воспроизведения поток HTTP/CTP p2pcam занят, поэтому критичные команды (стоп, mute, PTZ) идут через отдельный `telnetd` на :2324 (постоянная сессия), а не через CTP. «Звук вкл» (`{"action":"unmute"}`) возвращает уровень 42; запуск любой песни сам снимает mute.
- **Банк песен** — загруженные треки сохраняются на ПК в `camweb/voicebank/`; после перезагрузки камеры сервер сам заливает их обратно в `/tmp/VOICE` через `/bin/httpclt getfile`. Песня, уже лежащая на камере, при первом нажатии Play подтягивается в банк (`httpclt multi` → `/api/bank/fromcam`, chunked multipart).
- **Свет и оптика** — `/whitelight?mode=on|off|auto`, `/irctrl?mode=on|off`, `/ircut?mode=day|night|auto`, `/redinfra`, `/buleled`, `/reloadcfg`, `/ircut_only`, `/testdualsensor` + произвольный CGI-запрос (`GET /<path>` на :8001).
- **Звук** — список `/tmp/VOICE`, проигрывание `GET :8001/playaudio?file=/tmp/VOICE/<file>`, загрузка **MP3 / WAV / M4A / OGG / FLAC / AAC**: ffmpeg конвертирует в WAV A-law 8 кГц моно (до 180 с), отдаёт по временной ссылке `GET /dl/<token>.wav`, камера скачивает сама через `/bin/httpclt getfile` в `/tmp/VOICE/<ascii_name>.wav`.
- **Root-консоль** — WebSocket `/api/ws`, сервер сам поднимает `telnetd -l /bin/sh -p 2324` через CTP-exec, если порт закрыт, и мостит shell в браузер (стрелки, Ctrl+C/D/L, вставка).
- **Резервный exec** — `POST /api/exec` → CTP/1.0 exec (`popen()` от root).

## Ключевой вектор

`GET :8001` и `:554` понимают `CTP/1.0`:

```
CMD exec CTP/1.0\r\nContent-Length: N\r\n\r\n<shell-команда>
```

`p2pcam` (`cmd_exec_handler`) отдаёт строку в `popen(cmd, "r")` от `uid=0`. Аутентификации нет.
Это штатная функция p2pcam — переживает перезагрузку, флеш не трогается.

Полезные ручки: `camroot.py exec "<cmd>"`, `camroot.py telnetd 2324`, `camroot.py shell 2324`.

## Сеть

- Камера: `192.168.1.125`, ПК: `192.168.1.123`.
- Сервер биндит исходящие сокеты к `192.168.1.123` (`CAMWEB_SRC`): VPN-интерфейс `happ-default-tun` с маршрутом `128.0.0.0/1` перехватывает LAN-адреса и отвечает фальшивыми TCP-приёмами.
- Слушает `0.0.0.0:8088` (`CAMWEB_HOST`), в LAN входа без пароля — не пробрасывать порт наружу.
- Переменные: `CAM_IP`, `CAMWEB_SRC`, `CAMWEB_HOST`, `CAMWEB_PORT`.
