# Миграция с WDTT-Plus на FreeTurn

> **Область:** Routeweave на Ubuntu/Debian, systemd, ядерный WireGuard.
> Заменяет сервер WDTT-Plus v20 на FreeTurn v5.0.0; Android-клиент —
> FreeTurn v6.0.0. Внешний UDP-порт `56000`, подсеть клиентов
> `10.66.66.0/24` и настройки Telegram-прокси на устройствах не меняются.

FreeTurn — ядро `hackdiaz-dev/free-turn-proxy` v5.0.0. Сервер ставится как
systemd-юнит с закреплённым бинарником, без Docker. Android-клиент —
`hackdiaz-dev/turn-proxy-android` v6.0.0; Routeweave не включает его в
поставку, а приложение «VPN Авто» управляет им через intent.

Миграция обратима в течение одного релиза: установщик выключает `wdtt`, но
не удаляет `/etc/wdtt`, `/usr/local/bin/wdtt-server` и `wdtt.service`.

## 1. Что меняется

| Компонент | Было (WDTT-Plus) | Стало (FreeTurn) |
|---|---|---|
| Серверное ядро | WDTT-Plus v20, `wdtt-server` | FreeTurn v5.0.0, `/opt/free-turn-proxy/server` |
| Управление | `/opt/wdtt-installer/install.sh` | `/usr/local/bin/freeturn` |
| systemd | `wdtt.service` | `free-turn-proxy.service` |
| VPN-интерфейс | `wdtt0` | `ft-wg0` (`wg-quick@ft-wg0.service`) |
| Внешний порт | `56000/udp` | `56000/udp` (не меняется) |
| Внутренний WireGuard | `56001/udp` | `51820/udp`, Routeweave его не открывает |
| Подсеть клиентов | `10.66.66.0/24`, шлюз `10.66.66.1` | та же |
| Ключ обфускации | конфиг WDTT | `/etc/routeweave/freeturn.env` (`0600`) |
| Ссылка клиенту | конфиг WDTT | `freeturn://…` |
| Health-монитор | `routeweave-wdtt-health.*` | `routeweave-freeturn-health.*` |
| Compose override | `docker-compose.wdtt.yml`, `WDTT_SERVER_IP` | `docker-compose.vpn.yml`, `VPN_SERVER_IP` |
| Drop-in Docker | `docker.service.d/10-wdtt.conf` | `docker.service.d/10-vpn.conf` |
| Android | WDTT-клиент | FreeTurn v6.0.0 + «VPN Авто» 1.4 |

Что остаётся прежним:

- внешний адрес и порт `56000/udp` — правило проброса на роутере менять не
  нужно;
- подсеть `10.66.66.0/24`, адрес шлюза `10.66.66.1` и `ip rule` priority
  `8990`;
- tg-ws-proxy на `10.66.66.1:1443` и настройки Telegram-прокси на телефонах;
- панель на `PANEL_PORT` (по умолчанию `8080`) и DNS шлюза.

## 2. Требования

- Ubuntu 22.04+ или Debian 12+ — требование самого Routeweave (Python 3.10+).
- systemd и WireGuard в ядре. Проверка:
  ```bash
  sudo ip link add dev ftwgprobe type wireguard && sudo ip link del ftwgprobe
  ```
  Если команда не создаёт интерфейс (OpenVZ/LXC без модуля), FreeTurn в режиме
  `--backend=new` не поднимется.
- Архитектура сервера: `amd64` или `arm64`. Другие архитектуры установщик
  Routeweave не поддерживает.
- Публичный IPv4 и проброс `56000/udp` на роутере, если шлюз за NAT.
- Доступ к `github.com` для загрузки `install.sh` и `server-linux-<arch>`.
- root/sudo. `wireguard-tools`, `iptables`, `qrencode` устанавливаются по
  необходимости.
- Свободный `56000/udp`: на время миграции установщик выключает `wdtt`,
  потому что порт общий.

`FT_HOST` нужен, если публичный IPv4 определяется неверно или ссылки должны
содержать домен. По умолчанию установщик подставляет внешний IPv4.

## 3. Установка

### 3.1. Новая установка

```bash
cd /путь/к/routeweave
sudo env INSTALL_FREETURN=yes FT_HOST=vpn.example.com bash install.sh
```

`FT_HOST` можно не задавать — тогда будет определён публичный IPv4. Если
хост за NAT и внешний адрес не определяется, задайте адрес явно, иначе
ссылки `freeturn://` получат неверный `peer`.

Без `INSTALL_FREETURN=yes` FreeTurn не ставится: по умолчанию установщик
поднимает только ядро Routeweave (mihomo, firewall, панель). `--defaults`
также оставляет FreeTurn выключенным.

### 3.2. Переменные установки

| Переменная | Значение | Назначение |
|---|---|---|
| `INSTALL_FREETURN` | `yes`/`no`, по умолчанию `no` | поставить FreeTurn вместо WDTT-Plus |
| `FT_HOST` | IP или домен, необязательно | адрес сервера в ссылках клиентов; пусто = определить публичный IPv4 |
| `INSTALL_WDTT` | `yes`/`no` | **устаревший алиас** `INSTALL_FREETURN`; принимается с предупреждением |

`WG_SUBNET` в `/etc/routeweave/.env` остаётся `10.66.66.0/24`. Не меняйте его
после выдачи клиентских ссылок: подсеть зашита в конфиг `ft-wg0` и в
WireGuard-конфиги клиентов. Если изменить её, все ссылки придётся выдать
заново.

Ключ обфускации не хранится в `.env`. Установщик создаёт
`/etc/routeweave/freeturn.env` с правами `0600 root:root`; FreeTurn хранит
свои копии в `/opt/free-turn-proxy/install.conf` и `run.env` (создаются с
`umask 077`). Не копируйте эти файлы в репозиторий, чаты и публичные бэкапы.

### 3.3. Что делает установщик

1. Проверяет preflight, ставит пакеты и поднимает ядро Routeweave.
2. Скачивает `install.sh` и `server-linux-<arch>` из релиза FreeTurn v5.0.0,
   сверяет sha256 и раскладывает в `/opt/free-turn-proxy/`
   (`install.sh`, `server`, `version`), создаёт `/usr/local/bin/freeturn`.
3. Если найден WDTT-Plus, выключает `wdtt`: порт `56000/udp` общий, два
   сервера одновременно не поднимутся. Файлы WDTT не удаляются — это
   запасной путь для отката.
4. Создаёт или сохраняет ключ обфускации в
   `/etc/routeweave/freeturn.env` (`0600`).
5. Вызывает
   `freeturn apply --method=systemd --backend=new --version=v5.0.0`:
   создаёт `ft-wg0`, `wg-quick@ft-wg0.service` и
   `free-turn-proxy.service`. `ft-wg0` слушает `51820/udp` на всех
   интерфейсах; Routeweave не добавляет для него `ACCEPT` и не пробрасывает
   порт. Backend FreeTurn ходит на `127.0.0.1:51820`. Внешний вход —
   `0.0.0.0:56000/udp`.
6. Удаляет из `/etc/wireguard/ft-wg0.conf` строки `PostUp`/`PostDown` с
   `MASQUERADE` и `FORWARD`: NAT и forwarding делает Routeweave. Строка
   `TCPMSS --clamp-mss-to-pmtu` остаётся.
7. Перезапускает `wg-quick@ft-wg0` и `routeweave-firewall`, включает
   `routeweave-freeturn-health.timer`.
8. Если используется tg-ws-proxy, подключает compose override
   `docker-compose.vpn.yml` (второй bind `10.66.66.1:1443`) и drop-in
   `/etc/systemd/system/docker.service.d/10-vpn.conf`, чтобы Docker стартовал
   после появления `ft-wg0`.

### 3.4. Закреплённые суммы

Установщик принимает только эти sha256 (v5.0.0):

| Файл | sha256 |
|---|---|
| `install.sh` | `970c2a6dda802bc2ba58be8ad94e66e2d602fb0248c4c00003eba7b77eefe14b` |
| `server-linux-amd64` | `ee697992e4bc75e6d7aa1e83ce0bfd9e9268bf38be4bc3f2969a1b6a32612a4c` |
| `server-linux-arm64` | `80237ea4e4059a3e2a73e53a3890e7e4a1a7d9c4f73f380b9c8f359d70918c16` |

Скачанный `install.sh` не запускается как установщик (никакого
`curl … | bash`): после проверки суммы он используется только как CLI
`freeturn`. `--allow-unverified`/`ALLOW_UNVERIFIED=yes` отключает проверку
скачанных архивов только для отладки, но не отключает проверку FreeTurn и
коммита zapret; на рабочем шлюзе применять его нельзя.

## 4. Проверка после установки

### 4.1. Службы и интерфейсы

```bash
systemctl status free-turn-proxy --no-pager
systemctl status wg-quick@ft-wg0 --no-pager
wg show ft-wg0
ss -lunp | grep 56000
ss -lunp | grep 51820
sudo freeturn probe
```

Ожидаемо:

- `free-turn-proxy.service` — `active (running)`;
- `wg-quick@ft-wg0.service` — `active (exited)`, интерфейс `ft-wg0`
  существует;
- `wg show ft-wg0` показывает `listening port: 51820`; пиры появляются после
  подключения клиентов;
- `56000/udp` слушается на всех адресах, процесс — `server`;
- `51820/udp` — внутренний WireGuard: `freeturn` подключается к
  `127.0.0.1:51820`; `ss` покажет `0.0.0.0:51820`, потому что `wg-quick` не
  умеет bind на loopback. Routeweave не добавляет `ACCEPT` и не
  пробрасывает порт; не добавляйте `51820` в `WAN_PORTS`. Если ufw выключен,
  а политика `INPUT` — `ACCEPT`, закройте порт в `INPUT` вручную;
- `freeturn probe` возвращает JSON с `"installed":true`, `"running":true`,
  `"method":"systemd"` и версией `v5.0.0`.

Проверьте, что в `ft-wg0.conf` не осталось обходных правил:

```bash
sudo grep -E '^(PostUp|PostDown)' /etc/wireguard/ft-wg0.conf
```

Допустимы только строки с `TCPMSS --clamp-mss-to-pmtu`. Если видите
`MASQUERADE` или `FORWARD`, значит конфиг не был очищен: запустите
`install.sh` Routeweave повторно, не `freeturn apply` вручную.

### 4.2. Firewall и маршрутизация

```bash
ip rule show | grep 8990
sudo iptables -S ROUTEWEAVE-FWD
systemctl status routeweave-firewall --no-pager
```

Ожидаемо:

- `ip rule` содержит `8990: from all to 10.66.66.0/24 lookup main`;
- в `ROUTEWEAVE-FWD` есть правила для `ft-wg0`: forwarding из интерфейса и
  возвратный путь `-i Meta -o ft-wg0` для `RELATED,ESTABLISHED`;
- `routeweave-firewall.service` активен, ошибок в `systemctl status` нет.

Если ufw активен, проверьте внешний порт:

```bash
sudo ufw status | grep 56000
```

Правило `56000/udp` должно быть разрешено: это единственный порт FreeTurn,
предназначенный для внешнего доступа.

### 4.3. tgws, Telegram и панель

```bash
docker ps --filter name=routeweave-tgwsproxy
ss -ltnp | grep 1443
```

Ожидаемо: контейнер `routeweave-tgwsproxy` работает, порт `1443/tcp`
опубликован на `SERVER_IP` и на `10.66.66.1`. Настройки Telegram-прокси на
телефонах менять не нужно: адрес `10.66.66.1:1443` и подсеть те же.

Панель открывается по `http://SERVER_IP:8080` (или вашему `PANEL_PORT`);
проверьте, что статус шлюза и `WG_SUBNET` отображаются, а ошибок в
`systemctl status routeweave-panel` нет.

### 4.4. Health-монитор

```bash
systemctl status routeweave-freeturn-health.timer --no-pager
sudo tail -n 1 /var/log/routeweave/freeturn-health.log
```

В строке должны быть поля `ft=` (состояние `free-turn-proxy`), `wg_peers=`
(число пиров `ft-wg0`) и `wg_peers_2m=` (активность за две минуты). Таймер
включается установщиком; если он `inactive`, проверьте
`systemctl status routeweave-freeturn-health.service` и журнал:
`journalctl -u routeweave-freeturn-health -n 50`.

### 4.5. WDTT после миграции

```bash
systemctl is-active wdtt
ss -lunp | grep 56000
```

После успешной миграции `wdtt` должен быть `inactive` (или `unknown`, если
юнита нет), а `56000/udp` — слушаться FreeTurn. Не запускайте оба сервера
одновременно: порт один.

## 5. Выдача клиенту ссылки

```bash
sudo freeturn client add phone
```

Имя начинается с латинской буквы или цифры, дальше — латиница, цифры, `.`,
`_`, `-`, всего до 32 символов. Команда создаёт
клиента, WireGuard-конфиг и ссылку `freeturn://…`. Ссылка равносильна
ключам: не публикуйте её в общих чатах и не переиспользуйте на нескольких
устройствах.

Показать ссылку и QR ещё раз:

```bash
sudo freeturn client qr phone
```

Отозвать клиента:

```bash
sudo freeturn client remove phone
```

Файлы клиента лежат в `/opt/free-turn-proxy/clients/<имя>/` (`<имя>.conf`,
`<имя>.link`). Их можно забрать по SSH, если веб-раздача недоступна.

### 5.1. Порт 8088 и QR

`freeturn client qr` поднимает временный веб-сервер на `8088/tcp` и печатает
URL с QR-кодом. Routeweave не открывает `8088` в своём firewall, но сам
FreeTurn на время раздачи добавляет правило в ufw/iptables (TTL по умолчанию
15 минут) и затем снимает его. Порт не пробрасывайте на роутере: если шлюз
доступен извне, QR-страница тоже может быть доступна, пока идёт раздача.

Смотреть QR с ноутбука — через SSH-туннель:

```bash
ssh -L 8088:127.0.0.1:8088 user@шлюз
```

Затем откройте напечатанный URL, заменив в нём адрес и порт на
`127.0.0.1:8088`. Не публикуйте `8088` на роутере и не оставляйте раздачу
включённой дольше, чем нужно: по ссылке доступен приватный ключ клиента.

## 6. Android-клиент FreeTurn

1. Установите FreeTurn v6.0.0 из релиза проекта:
   `freeturn-6.0.0-arm64-v8a.apk` или `freeturn-6.0.0-armeabi-v7a.apk` под
   архитектуру телефона. Требования: Android 7.0+, ARM.
2. Импортируйте ссылку `freeturn://…`: откройте её на устройстве или
   вставьте в приложении (импорт подключения). Ссылка содержит адрес
   сервера, ключ обфускации, Client ID и WireGuard-конфиг.
3. Включите в настройках FreeTurn **«Внешнее управление»** — без этого
   «VPN Авто» не сможет запускать и останавливать прокси.
4. Разрешите VPN-подключение и, если приложение попросит, отключите
   оптимизацию батареи для стабильной работы в фоне.

Ссылка `freeturn://` не содержит ссылку на звонок: в режиме Relay её нужно
добавить в приложении отдельно, в режиме Direct она не требуется. Routeweave
выдаёт только серверную ссылку и не управляет звонками.

FreeTurn — отдельное приложение под GPL-3.0. Routeweave не включает его APK
в репозиторий; «VPN Авто» взаимодействует с ним через intent, а не через
общий код.

## 7. «VPN Авто» 1.4

Приложение «VPN Авто» (`android/`) управляет FreeTurn через
activity-alias:

- компонент: `com.freeturn.app.service.ProxyShortcutActivity`;
- действия: `com.freeturn.app.START_PROXY` и
  `com.freeturn.app.STOP_PROXY`.

Правила «VPN Авто» после миграции:

| Условие | Действие |
|---|---|
| Доверенная Wi-Fi | VPN выключен |
| Незнакомая Wi-Fi | Tailscale + exit node |
| Мобильная сеть | FreeTurn |

Чтобы «VPN Авто» мог запускать FreeTurn из фона, приложению нужно разрешение
**«Поверх других приложений»** (`SYSTEM_ALERT_WINDOW`). Без него Android
запрещает фоновый запуск activity, и «VPN Авто» показывает уведомление с
кнопкой запуска — нажмите её, чтобы подключиться вручную. Разрешение выдаётся
только «VPN Авто»; это осознанный opt-in, а не обязательное условие для
работы FreeTurn.

Автоматической паузы на доверенных Wi-Fi у FreeTurn нет. «Доверенные сети»
остаются только в «VPN Авто»: если запускать FreeTurn отдельно, на домашней
Wi-Fi он не отключится сам.

Обновите «VPN Авто» до версии 1.4: в ней WDTT заменён на FreeTurn, а
резервный запуск через уведомление учитывает ограничение фоновых activity.

## 8. Миграция с WDTT-Plus по шагам

### 8.1. Бэкап

Сделайте бэкап всего, что понадобится для отката:

```bash
sudo install -d -m 0700 /root/routeweave-backup
sudo tar -C / -czf /root/routeweave-backup/wdtt-$(date +%F).tar.gz \
  etc/wdtt \
  usr/local/bin/wdtt-server \
  etc/systemd/system/wdtt.service \
  etc/routeweave/.env
```

Если какого-то пути нет (например, `/etc/wdtt` уже удалён), уберите его из
списка. Если есть `/root/wdtt-initial.json`, добавьте его в архив. Сохраните
состояние ufw:

```bash
sudo ufw status verbose | sudo tee /root/routeweave-backup/ufw-before.txt
```

Старые клиентские ссылки и конфиги WDTT не удаляйте до конца окна отката.
Убедитесь, что `56000/udp` проброшен на роутере и что вы знаете внешний
адрес шлюза для `FT_HOST`.

### 8.2. Порядок

1. Запустите установщик:
   ```bash
   cd /путь/к/routeweave
   sudo env INSTALL_FREETURN=yes FT_HOST=vpn.example.com bash install.sh
   ```
2. Установщик скачает и проверит FreeTurn, выключит `wdtt`, поднимет
   `ft-wg0` и `free-turn-proxy`, очистит `PostUp`/`PostDown` и перезапустит
   firewall.
3. Пройдите проверки из раздела 4. Особое внимание — `freeturn probe`,
   `ip rule` 8990 и строке `ft=` в health-логе.
4. Выдайте новые ссылки всем клиентам: старые WDTT-конфиги с FreeTurn не
   работают.
5. Обновите Android: установите FreeTurn v6.0.0, импортируйте ссылку,
   включите «Внешнее управление», обновите «VPN Авто» до 1.4 и выдайте
   разрешение «Поверх других приложений».
6. Проверьте Telegram-прокси на телефоне: настройки не меняются, tgws
   слушает `10.66.66.1:1443`.
7. Убедитесь, что `systemctl is-active wdtt` возвращает `inactive`, а
   `56000/udp` слушает FreeTurn.

### 8.3. Что сохраняется

- `/etc/wdtt`, `/usr/local/bin/wdtt-server`, `wdtt.service` — остаются на
  хосте, но `wdtt` выключен.
- Старые WDTT-ссылки — остаются в файлах, но не работают, пока FreeTurn
  занимает `56000/udp`.
- `WG_SUBNET`, `ip rule` 8990, tgws на `10.66.66.1:1443` — без изменений.
- `/etc/routeweave/.env` — обновляется с бэкапом, как при обычной повторной
  установке.

## 9. Откат

В течение одного релиза можно вернуться на WDTT-Plus:

```bash
sudo systemctl disable --now free-turn-proxy
sudo systemctl disable --now wg-quick@ft-wg0
sudo systemctl enable --now wdtt
```

Если ufw активен и правило было снято, верните внешний порт:

```bash
sudo ufw allow 56000/udp
```

Проверьте:

```bash
systemctl status wdtt --no-pager
ss -lunp | grep 56000
```

Старые WDTT-клиенты снова подключатся по своим прежним конфигам. Новые
ссылки `freeturn://` при этом работать не будут. Не запускайте
`free-turn-proxy` и `wdtt` одновременно: оба используют `56000/udp`.

После периода отката удалите неиспользуемые компоненты штатными средствами
(`uninstall.sh` Routeweave, `freeturn --uninstall`) и legacy-файлы WDTT.
Установщик Routeweave больше не обновляет WDTT и не гарантирует его
безопасность.

## 10. Известные ограничения

- **Лицензии.** Ядро FreeTurn — Happy Bunny License (HBL), MIT-подобная
  разрешительная лицензия с шутливым условием «You must be kind to bunnies».
  Android-клиент — GPL-3.0. Бинарь и APK в репозиторий не входят; при
  передаче третьим лицам обязанности лицензий лежат на распространителе.
  Подробности — в [`NOTICE`](../NOTICE).
- **Android-клиент не входит в поставку.** «VPN Авто» не содержит кода
  FreeTurn и работает через intent; для управления нужно включить «Внешнее
  управление» в FreeTurn.
- **Нет авто-паузы на доверенных Wi-Fi.** Доверенные сети живут только в
  «VPN Авто».
- **Веб-порт `8088` — только для ручного QR.** Routeweave его не открывает,
  но `freeturn client qr` сам временно добавляет правило в ufw/iptables.
  Не пробрасывайте порт на роутере, используйте SSH-туннель и не оставляйте
  раздачу включённой дольше TTL.
- **Relay требует ссылку на звонок.** `freeturn://` её не содержит; в режиме
  Direct звонок не нужен.
- **Один релиз на откат.** После периода отката legacy-файлы WDTT нужно
  удалить: они не обновляются и остаются неполной GPL-3.0-поставкой.
- **Ручной `freeturn apply` обходит санитайз.** После него проверьте
  `PostUp`/`PostDown` в `ft-wg0.conf` и при необходимости запустите
  `install.sh` Routeweave.
- **Только `amd64`/`arm64`.** Другие архитектуры сервера не поддерживаются.
- **Подсеть `ft-wg0` фиксируется при установке.** Смена `WG_SUBNET` требует
  пересоздания `ft-wg0` и выдачи новых ссылок.
- **FreeTurn ставится только systemd-методом.** Docker-режим upstream в
  Routeweave не используется.

## 11. Если что-то пошло не так

| Симптом | Что проверить |
|---|---|
| `free-turn-proxy` не стартует | `journalctl -u free-turn-proxy -n 100`; занят ли `56000/udp` (`ss -lunp`) |
| `ft-wg0` не поднимается | `systemctl status wg-quick@ft-wg0`; поддержку WireGuard ядром; `PostUp`/`PostDown` в конфиге |
| Клиент не подключается | `freeturn probe`; `FT_HOST` в ссылке; проброс `56000/udp`; `wg show ft-wg0` |
| Нет интернета через туннель | `ip rule` 8990; правила `ROUTEWEAVE-FWD`; `routeweave-firewall`; `sysctl net.ipv4.ip_forward` |
| Telegram-прокси не работает | `docker ps`; `ss -ltnp \| grep 1443`; адрес `10.66.66.1` в настройках телефона |
| «VPN Авто» не запускает FreeTurn | «Внешнее управление» в FreeTurn; разрешение «Поверх других приложений»; версия «VPN Авто» 1.4 |
| Health-лог пуст | `systemctl status routeweave-freeturn-health.timer`; `journalctl -u routeweave-freeturn-health` |

## 12. Ссылки

- [`README.md`](../README.md) — установка и параметры Routeweave.
- [`SECURITY.md`](../SECURITY.md) — модель угроз и supply chain.
- [`NOTICE`](../NOTICE) — лицензии сторонних компонентов.
- [`CHANGELOG.md`](../CHANGELOG.md) — история изменений.
- [`android/README.md`](../android/README.md) — сборка и настройка «VPN Авто».
- [FreeTurn v5.0.0](https://github.com/hackdiaz-dev/free-turn-proxy/releases/tag/v5.0.0)
- [FreeTurn Android v6.0.0](https://github.com/hackdiaz-dev/turn-proxy-android/releases/tag/v6.0.0)
