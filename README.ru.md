# printer-watch

Мониторинг сетевых принтеров с уведомлениями в Telegram и учётом расходников.

English version (main): [README.md](README.md).

Сервис опрашивает принтеры по SNMP (v1/v2c/v3), хранит историю в SQLite, следит за
доступностью, уровнями тонера и событиями принтера, ведёт склад картриджей и
отправляет уведомления в Telegram.

## Возможности

- автоматическое обнаружение принтеров в подсети по SNMP;
- сетевые и USB-принтеры в одном реестре; для USB есть Windows-агент
  (счётчик страниц и статусы через `/api/ingest`);
- статус: онлайн/офлайн, печать/ожидание/прогрев, счётчик страниц;
- уровни тонера/чернил/барабана в процентах, с порогами 15% и 5%;
- для HP, не отдающих уровень по стандартному MIB, процент берётся со
  встроенного веб-сервера принтера (LEDM `ConsumableConfigDyn.xml` у новых
  моделей и старая EWS `supply_status.htm` у P2055/P2035);
- события Printer MIB: нет бумаги, замятие, открыта крышка, мало тонера,
  ресурс барабана, перегрев печки и т. п.;
- уведомления в Telegram при смене состояния, с защитой от спама;
- поддержка форумов с темами: бот отвечает в тему команды, а уведомления
  шлёт в тему, выбранную командой `/thread`;
- ежедневная сводка;
- учёт картриджей: склад, установка, замена, история, остаток по страницам;
- веб-страница со статусом (без внешних зависимостей);
- экспорт метрик принтеров в Zabbix (trapper-протокол, TCP/10051);
- CLI для разовых проверок и отчётов.

## Быстрый старт (Windows/разработка)

```powershell
cd printer-watch
python -m venv .venv
.\.venv\Scripts\pip install -e .
copy .env.example .env
.\.venv\Scripts\python -m printerwatch init
.\.venv\Scripts\python -m printerwatch discover --subnet 10.1.1.0/24
.\.venv\Scripts\python -m printerwatch poll
.\.venv\Scripts\python -m printerwatch status
```

`init` импортирует принтеры из `config/printers.yaml` и каталог расходников из
`config/cartridges.yaml`. Свои принтеры описывайте по образцу
`config/printers.example.yaml`; конфиг с реальным парком в git не попадает
(в `.gitignore`), чтобы не публиковать внутренние данные.

## Telegram

1. Создайте бота у `@BotFather`, получите токен.
2. Пропишите токен в `.env` (chat_id пока можно оставить пустым) и запустите
   сервис.
3. Напишите боту `/start` — он ответит вашим `chat_id`.
4. Впишите `chat_id` и перезапустите. Итог:

```ini
TELEGRAM_BOT_TOKEN=123456:AA...
TELEGRAM_CHAT_ID=123456789
TELEGRAM_ADMIN_IDS=123456789
```

Проверка: `python -m printerwatch notify-test`.

Без токена сервис работает, но уведомления не отправляются.

## Основные команды

```text
printerwatch init                       создать БД и импортировать конфиги
printerwatch discover --subnet ...      найти принтеры (--add — добавить в БД)
printerwatch poll                       опросить все принтеры один раз
printerwatch status                     текущий статус
printerwatch printer 10.1.1.67 --location "2 этаж"   имя/место
printerwatch pages USB-01 5500          счётчик страниц для USB
printerwatch report --days 7            отчёт по страницам
printerwatch events --open              открытые события
printerwatch stock list                 склад
printerwatch stock add TK-1150 5        приход на склад
printerwatch install 10.1.1.67 TK-1200  установить картридж
printerwatch replace 10.1.1.67 TK-1200  заменить картридж
printerwatch backup data/backup.db      резервная копия SQLite
printerwatch notify-test                тестовое сообщение
printerwatch digest                     отправить сводку сейчас
printerwatch run                        запустить сервис (опрос + бот + web)
printerwatch web                        только веб-страница
printerwatch bot                        только Telegram-бот
```

## Учёт расходников

Каталог задаётся в `config/cartridges.yaml`:

```yaml
cartridges:
  - model: TK-1150
    kind: toner
    color: black
    yield_pages: 3000
    stock_qty: 0
    min_stock: 1
```

- `stock add` — приход; `stock remove` — списание; `stock set` — инвентаризация;
  `stock min` — минимальный остаток для отчёта «пора заказывать».
- Каталог из `cartridges.yaml` импортируется один раз; повторный запуск не
  затирает остатки и ручные правки.
- `install` ставит картридж на принтер, списывает 1 шт. со склада и запоминает
  счётчик страниц. `--no-stock` — не списывать (например, картридж уже стоит).
- `replace` закрывает предыдущую установку, считает напечатанные страницы,
  ставит новый картридж.
- **Автозапись замен**: если SNMP-уровень расходника резко вырос
  (≥ `PRINTERWATCH_REPLACE_JUMP`, по умолчанию 25 п.п.), сервис сам
  закрывает старую установку, открывает новую с текущим счётчиком и
  списывает 1 шт. со склада (`PRINTERWATCH_AUTO_STOCK=1`). Если картриджи
  у вас заправляют, а не меняют — выключите авто-списание, и в событии
  будет только подсказка `/stock remove`.
- Для принтеров, не отдающих уровень тонера по SNMP (часть HP), остаток
  оценивается по `yield_pages` и счётчику страниц.
- USB-принтеры (`connection: usb`) не опрашиваются. После
  `printerwatch pages <имя> <страниц>` сервис запоминает базовый счётчик и
  показывает оценку остатка по установленному картриджу.
- При `init` из YAML создаются записи «уже установленных» картриджей без
  списания склада. Это стартовая точка учёта; дальше замены оформляйте через
  `replace`, чтобы считались страницы и движение склада.
- Для USB-принтеров без сети счётчик вносится вручную (можно из Telegram:
  `/pages USB-01 5500`); после этого оценка остатка появляется в статусе,
  `/supplies` и на веб-странице.

Установленные картриджи и остаток по страницам видны в `status`, `report` и на
веб-странице.

## Веб-страница

По умолчанию `http://127.0.0.1:8090`. Включение и адрес:

```ini
PRINTERWATCH_WEB=1
PRINTERWATCH_WEB_HOST=0.0.0.0
PRINTERWATCH_WEB_PORT=8090
```

Страница только для чтения, без авторизации. Не публикуйте её в интернет;
доступ ограничивайте firewall/VPN.

На странице склада есть кнопки **− / +** и **«Сохранить»**: остатки можно
править прямо в браузере, изменения пишутся в историю склада. Правки разрешены
только из приватной сети; при необходимости задайте `PRINTERWATCH_WEB_EDIT_TOKEN`
— тогда страница дополнительно спросит токен.

## Развёртывание на VM (systemd)

Фактически развёрнут на VM `10.1.1.235` (Ubuntu, сеть принтеров); на этой же VM
работает Zabbix. Веб-страница: `http://10.1.1.235:8090`.
Нужен исходящий доступ к принтерам по UDP/161 и к `api.telegram.org:443`.

```bash
# из корня репозитория на VM
sudo bash deploy/install.sh
sudo nano /etc/printerwatch/printerwatch.env   # токен и chat_id
sudo systemctl restart printerwatch
systemctl status printerwatch
journalctl -u printerwatch -f
```

Скрипт создаёт пользователя `printerwatch`, ставит пакет в venv, копирует
конфиги в `/etc/printerwatch`, базу — в `/var/lib/printerwatch`, включает
systemd-юнит. Повторный запуск обновляет код, не трогая конфиги и базу.

### Новая VM на ProxMox — чек-лист

- Ubuntu 22.04/24.04 LTS, 1–2 vCPU, 1 ГБ RAM, 10 ГБ диска.
- Статический IP в сети принтеров: фактически `10.1.1.235/24`, шлюз `10.1.1.1`,
  DNS `10.1.1.5`.
- Разрешить исходящие: UDP/161 к `10.1.1.0/24`, TCP/443 к `api.telegram.org`.
- Открыть TCP/8090 только для админской подсети (или не открывать, если
  достаточно CLI/Telegram).
- Проверить, что с VM виден SNMP:
  `/opt/printerwatch/.venv/bin/python -m printerwatch discover --subnet 10.1.1.0/24`
- Заполнить имя/место: `printerwatch printer 10.1.1.67 --name ... --location ...`
  (или отредактировать `/etc/printerwatch/printers.yaml` **до** первого
  `install.sh`).
- Закрепить адреса принтеров DHCP-резервированием, иначе IP будут меняться
  и мониторинг «потеряет» устройства.
- Настроить бэкап файла `/var/lib/printerwatch/printerwatch.db`:
  `/opt/printerwatch/.venv/bin/python -m printerwatch backup /backup/printerwatch-$(date +%F).db`
  (безопасно на работающем сервисе).

### Telegram: первый запуск без chat_id

Можно указать только `TELEGRAM_BOT_TOKEN`, оставив `TELEGRAM_CHAT_ID` пустым.
Бот запустится и на команду `/start` ответит вашим `chat_id`; после этого
впишите его в env и перезапустите сервис.

Пути в unit-файле: код `/opt/printerwatch`, конфиг `/etc/printerwatch`,
данные `/var/lib/printerwatch`.

## Docker / docker-compose

```bash
cp .env.example .env                      # токен Telegram и прочие настройки
cp config/printers.example.yaml config/printers.yaml
docker compose up -d --build
docker compose logs -f printerwatch
```

- образ собирается из `Dockerfile` (python:3.12-slim, непривилегированный
  пользователь);
- `config/` монтируется в `/config` только для чтения (реальный
  `printers.yaml` в образ не попадает — он в `.dockerignore`);
- база лежит в томе `printerwatch-data` (`/data`);
- при старте контейнер идемпотентно запускает `printerwatch init`;
- порт `8090` проброшен только на `127.0.0.1`; для доступа с других машин
  поставьте перед ним reverse-proxy (nginx/caddy);
- для опроса принтеров контейнеру нужен доступ к ним по UDP/161 и, для
  уровней HP, по TCP/80.

### Существующая VM: контейнер вместо systemd

Если printerwatch уже установлен на VM через `deploy/install.sh` (код в
`/opt/printerwatch`, конфиги в `/etc/printerwatch`, БД в
`/var/lib/printerwatch`), его можно перевести в контейнер без переноса данных.
Используйте `deploy/docker-compose.vm.example.yml` как compose-файл в отдельном
каталоге проекта (например `/srv/printerwatch`):

```bash
sudo systemctl disable --now printerwatch.service
sudo mkdir -p /srv/printerwatch
sudo cp deploy/docker-compose.vm.example.yml /srv/printerwatch/docker-compose.yml
# проверьте, что user: "UID:GID" = `id -u printerwatch`:`id -g printerwatch`
cd /srv/printerwatch
sudo docker compose up -d --build
sudo docker compose ps
sudo docker compose logs -f printerwatch
```

- `network_mode: host` сохраняет прежнюю сеть: web UI на `:8090` и Zabbix
  trapper `127.0.0.1:10051`, порты не публикуются;
- `user` = UID:GID пользователя `printerwatch` на хосте, существующие файлы
  монтируются bind-mount'ом (`/var/lib/printerwatch:/data`,
  `/etc/printerwatch/printers.yaml:/config/printers.yaml:ro`, ...);
- окружение берётся из `/etc/printerwatch/printerwatch.env`; compose
  переопределяет только пути БД/конфигов внутри контейнера;
- хостовые таймеры (`printerwatch-backup.timer`,
  `printerwatch-zabbix-sync.timer`) продолжают работать с теми же файлами;
  `printerwatch.service` держите отключённым, чтобы работал только один опросчик;
- обновление: синхронизировать код в `/opt/printerwatch` и снова выполнить
  `sudo docker compose up -d --build`.

## SNMPv3 (authPriv)

Помимо v1/v2c поддерживается SNMPv3 (USM). Параметры задаются на принтер в
`printers.yaml`:

```yaml
printers:
  - ip: 10.1.1.90
    name: printer-snmpv3
    snmp_version: "3"
    snmp_user: printerwatch
    snmp_sec_level: authPriv        # noAuthNoPriv | authNoPriv | authPriv
    snmp_auth_proto: sha            # md5 | sha | sha224 | sha256 | sha384 | sha512
    snmp_auth_pass: "auth-password-8+"
    snmp_priv_proto: aes            # des | 3des | aes | aes192 | aes256
    snmp_priv_pass: "priv-password-8+"
```

После правки конфига выполните `printerwatch init` (перезапуск сервиса
подхватит параметры из БД). Автообнаружение (`discover`) по-прежнему ходит
только по v2c community.

## Уровни тонера HP (LEDM / EWS)

Стандартный Printer MIB у части HP отдаёт `prtMarkerSuppliesLevel = -2`
(«неизвестно»). Тогда printerwatch (если включено `PRINTERWATCH_HP_WEB=1`,
по умолчанию) запрашивает веб-сервер принтера:

1. `GET /DevMgmt/ConsumableConfigDyn.xml` — новые LaserJet Pro/Enterprise
   (M428, M404 и т.п.), элемент `ConsumablePercentageLevelRemaining`. У
   заправленных/неоригинальных картриджей HP процент не публикует — уровень
   останется «неизвестно» (это ограничение принтера);
2. `GET /hp/device/supply_status.htm` (или `/hp/device/index.htm`) — старые
   модели (P2055/P2035): ячейка вида `21%` в строке картриджа.

Сетевой доступ к принтерам по HTTP должен быть разрешён. Отключить —
`PRINTERWATCH_HP_WEB=0`.

## Архитектура

```text
раз в N минут
  SNMP GET/WALK ──> SQLite ──> Telegram (события, сводка)
                      │
                      ├──> встроенная web-страница :8090
                      └──> CLI-отчёты
Telegram bot (long polling) ──> команды /status /stock /install /thread ...
```

Один процесс `python -m printerwatch run` содержит опросчик, диспетчер
уведомлений, Telegram-бота и HTTP-сервер.

## USB-принтеры: Windows-агент

`deploy/win-agent/` — маленький агент для ПК, к которым подключены
USB-принтеры (подробности в `deploy/win-agent/README.md`):

1. Включите журнал печати (один раз, админ):
   `wevtutil sl Microsoft-Windows-PrintService/Operational /e:true`
2. Настройте `agent.json`: имя очереди Windows → имя/IP принтера в printerwatch.
3. `python agent.py` — проверка; `python install-task.py` — задача Планировщика
   (запуск каждую минуту).

Агент читает события печати (Event ID 307, «напечатано N страниц»), копит
абсолютный счётчик и отправляет в `POST /api/ingest` (права как у веб-страницы:
приватная сеть и/или `PRINTERWATCH_WEB_EDIT_TOKEN`). Статусы очередей
(«Нет бумаги», «Замятие» и т.п.) прикладываются по расписанию
`status_interval`. После этого у USB-принтеров работают страницы, статусы и
оценка остатка картриджа — как у сетевых.

## Zabbix-интеграция

printerwatch отправляет метрики принтеров в Zabbix через **trapper**-items
(протокол zabbix-sender, чистый Python, TCP:10051) после каждого опроса и
после приёма данных Windows-агента USB-принтеров.

Техническое имя хоста в Zabbix — поле `ip` принтера: для сетевых это IP,
для USB — код вида `USB-03`. Отображаемое имя хоста — имя принтера.

Метрики на хост принтера:

| Ключ | Значение |
| --- | --- |
| `printerwatch.online` | 1 — сетевой отвечает по SNMP или по USB приходят данные агента; 0 — нет |
| `printerwatch.status` | 0 — недоступен/офлайн, 1 — в норме (ожидание), 2 — печать, 3 — предупреждение или нет ответа SNMP, 4 — ошибка |
| `printerwatch.pages` | счётчик страниц |
| `printerwatch.uptime` | аптайм в секундах (сетевые, из sysUpTime) |
| `printerwatch.alerts` | число активных событий Printer MIB (сетевые) |
| `printerwatch.last_poll` | unix-время последнего снимка |
| `printerwatch.supply_low` | 1, если расходник (тонер, чернила, барабан, девелопер) ≤ `PRINTERWATCH_LOW_WARN` |
| `printerwatch.toner[<цвет>]` | уровень в процентах: `black`, `cyan`, `magenta`, `yellow`, `drum`, `developer`; у моно-принтеров без цвета ключ нормализуется в `toner[black]` |

На сводном хосте `printerwatch`:

| Ключ | Значение |
| --- | --- |
| `printerwatch.printers_total` | всего принтеров |
| `printerwatch.printers_online` | онлайн |
| `printerwatch.low_supplies` | расходников с низким уровнем |
| `printerwatch.events_open` | открытых событий |
| `printerwatch.stock_low` | моделей картриджей, которые пора заказывать |

Порядок настройки:

1. Задайте `PRINTERWATCH_ZABBIX=10.1.1.235:10051` в env (Zabbix на той же VM).
2. Создайте или обновите хосты, items и триггеры из БД printerwatch:
   ```bash
   ZABBIX_PASSWORD=... python3 deploy/zabbix_sync.py
   ```
   Скрипт идемпотентен: создаёт недостающее, обновляет и переименовывает
   изменившееся, удаляет устаревшее (например, старый `toner[unknown]`).
   Повторный запуск безопасен.

Скрипт создаёт группу `Printers`, хост на каждый принтер (сетевой и USB),
сводный хост `printerwatch` и триггеры:

- «Принтер <имя> (<ip>) офлайн» — `last(/<host>/printerwatch.online)=0`, Average;
- «Нет данных от <имя> 20 минут» — `nodata(/<host>/printerwatch.online,20m)=1`, Warning
  (для USB-хостов, от которых агент ещё ни разу не присылал данных, не создаётся);
- «Расходник (<цвет>) на <имя> заканчивается» — `last(/<host>/printerwatch.toner[<цвет>])<15`, Warning;
- «Расходник (<цвет>) на <имя> критичен» — `<5`, High;
- «Пора заказывать картриджи» на сводном хосте — `last(/printerwatch/printerwatch.stock_low)>0`, Warning.

На VM синхронизация идёт по таймеру `printerwatch-zabbix-sync.timer`
(ежедневно ~03:30, `Persistent=true`): юнит
`printerwatch-zabbix-sync.service` запускает
`/opt/printerwatch/.venv/bin/python /opt/printerwatch/deploy/zabbix_sync.py`
с `EnvironmentFile=/etc/printerwatch/printerwatch.env` и
`/etc/printerwatch/zabbix.env` (`ZABBIX_URL` по умолчанию
`http://127.0.0.1:8081/api_jsonrpc.php`, `ZABBIX_USER=Admin`,
`ZABBIX_PASSWORD=...`; файл `root:root`, права 600; пример —
`deploy/zabbix.env.example`). Ручной запуск и логи:

```bash
sudo systemctl start printerwatch-zabbix-sync.service
journalctl -u printerwatch-zabbix-sync
```

SNMP-хосты сети (коммутаторы, MikroTik) добавляются скриптом
`deploy/zabbix_snmp_hosts.py` с шаблонами «Generic by SNMP» и т.п.

Веб-страницу можно встроить в дашборд Zabbix URL-виджетом: включите режим
`?embed=1` и same-origin прокси nginx `/printerwatch/`.

## Бэкапы

Ежедневно в 03:00 (таймер `printerwatch-backup.timer`, `Persistent=true`,
случайная задержка до 5 мин) скрипт `/opt/printerwatch/deploy/backup.sh`
создаёт в `/var/backups/printerwatch` два архива:
`printerwatch-YYYY-MM-DD.db.gz` (SQLite через `python -m printerwatch backup`,
безопасно на работающем сервисе) и `zabbix-YYYY-MM-DD.sql.gz`
(`sudo -u postgres pg_dump zabbix | gzip`). Хранятся бэкапы каждого вида за
последние 14 дней, права файлов `640 root:printerwatch`.

Проверить: `systemctl list-timers printerwatch-backup.timer`,
`systemctl status printerwatch-backup.service`,
`journalctl -u printerwatch-backup.service -n 50 --no-pager`; ручной запуск:
`sudo systemctl start printerwatch-backup.service`. Каталог и срок хранения
переопределяются переменными `BACKUP_DIR` и `RETENTION_DAYS` при запуске
скрипта вручную.

## Ограничения

- Некоторые принтеры (отдельные Kyocera, старые HP, заправленные картриджи HP)
  не отдают уровень тонера ни по стандартному Printer MIB, ни через веб-сервер.
  Для них работает учёт по установленному картриджу и счётчику страниц.
- SNMP должен быть разрешён на принтерах (обычно community `public`).
  Поддерживаются v1/v2c и SNMPv3 (USM, authPriv/authNoPriv/noAuthNoPriv);
  автообнаружение работает только по v2c.
- Не используйте один и тот же Telegram-бот для другого polling-сервиса:
  `getUpdates` может читать только один процесс.
- Коды событий у Kyocera частично vendor-specific; сервис реагирует на
  стандартные коды и не считает `powerUp`/`powerDown` проблемами.
- Для сканирования подсети нужен доступ к UDP/161 всех адресов.

## Разработка

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

Тесты также запускаются через `pytest`; линтер — `ruff check printerwatch tests`.

Лицензия: MIT (см. `LICENSE`).
