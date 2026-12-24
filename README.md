# printer-watch

Network printer monitoring with Telegram notifications and consumables inventory.

Russian version: [README.ru.md](README.ru.md).

The service polls printers over SNMP (v1/v2c/v3), keeps history in SQLite,
tracks availability, toner levels and printer alerts, manages cartridge stock
and sends notifications to Telegram.

## Features

- automatic discovery of printers in a subnet via SNMP;
- network and USB printers in a single registry; a Windows agent covers USB
  printers (page counter and statuses via `/api/ingest`);
- status: online/offline, printing/idle/warming up, page counter;
- toner/ink/drum levels in percent with 15% and 5% thresholds;
- for HP models that do not expose levels via the standard MIB, percentages are
  taken from the printer's built-in web server (LEDM
  `ConsumableConfigDyn.xml` on newer models, legacy EWS `supply_status.htm` on
  P2055/P2035);
- Printer MIB alerts: paper out, jam, cover open, toner low, drum life, fuser
  overheat, etc.;
- Telegram notifications on state changes with anti-spam protection;
- Telegram forum support: the bot replies to the command's thread, while alerts
  go to the thread selected with `/thread`;
- daily digest;
- cartridge inventory: stock, install, replace, history, page-based estimates;
- built-in web page (no external dependencies);
- export of printer metrics to Zabbix (trapper protocol, TCP/10051);
- CLI for one-off checks and reports.

## Quick start (Windows/development)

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

`init` imports printers from `config/printers.yaml` and the consumables catalog
from `config/cartridges.yaml`. Describe your printers following
`config/printers.example.yaml`; the real fleet config is git-ignored to keep
internal data private.

## Telegram

1. Create a bot via `@BotFather` and get its token.
2. Put the token into `.env` (`chat_id` may stay empty for now) and start the
   service.
3. Send `/start` to the bot — it will reply with your `chat_id`.
4. Put `chat_id` into `.env` and restart. Result:

```ini
TELEGRAM_BOT_TOKEN=123456:AA...
TELEGRAM_CHAT_ID=123456789
TELEGRAM_ADMIN_IDS=123456789
```

Check: `python -m printerwatch notify-test`.

Without a token the service still runs, but does not send notifications.

## Main commands

```text
printerwatch init                       create DB and import configs
printerwatch discover --subnet ...      find printers (--add — add to DB)
printerwatch poll                       poll all printers once
printerwatch status                     current status
printerwatch printer 10.1.1.67 --location "2nd floor"   name/location
printerwatch pages USB-01 5500          page counter for a USB printer
printerwatch report --days 7            page report
printerwatch events --open              open events
printerwatch stock list                 stock
printerwatch stock add TK-1150 5        add to stock
printerwatch install 10.1.1.67 TK-1200  install a cartridge
printerwatch replace 10.1.1.67 TK-1200  replace a cartridge
printerwatch backup data/backup.db      SQLite backup
printerwatch notify-test                test message
printerwatch digest                     send the digest now
printerwatch run                        run the service (polling + bot + web)
printerwatch web                        web page only
printerwatch bot                        Telegram bot only
```

## Consumables inventory

The catalog lives in `config/cartridges.yaml`:

```yaml
cartridges:
  - model: TK-1150
    kind: toner
    color: black
    yield_pages: 3000
    stock_qty: 0
    min_stock: 1
```

- `stock add` — receipt; `stock remove` — write-off; `stock set` — stocktake;
  `stock min` — minimum stock for the "time to reorder" report.
- The catalog from `cartridges.yaml` is imported once; re-running does not
  overwrite stock or manual edits.
- `install` assigns a cartridge to a printer, deducts 1 pcs from stock and
  records the page counter. `--no-stock` skips the deduction (e.g. the cartridge
  is already in the printer).
- `replace` closes the previous install, counts pages printed and installs a new
  cartridge.
- **Auto-recording replacements**: when the SNMP supply level jumps up
  (≥ `PRINTERWATCH_REPLACE_JUMP`, 25 p.p. by default), the service closes the
  old install, opens a new one with the current counter and deducts 1 pcs from
  stock (`PRINTERWATCH_AUTO_STOCK=1`). If your cartridges are refilled rather
  than replaced, disable auto-stock and the alert will only suggest
  `/stock remove`.
- For printers that do not report toner over SNMP, the remaining yield is
  estimated from `yield_pages` and the page counter.
- USB printers (`connection: usb`) are not polled over the network. After
  `printerwatch pages <name> <pages>` the service stores the base counter and
  shows a page-based estimate for the installed cartridge.
- On `init` the YAML creates "already installed" cartridge records without
  deducting stock. This is the starting point; use `replace` afterwards so pages
  and stock movements are tracked.
- For USB printers without a network the counter can be entered manually (also
  from Telegram: `/pages USB-01 5500`); the estimate then appears in status,
  `/supplies` and on the web page.

Installed cartridges and remaining page estimates are visible in `status`,
`report` and on the web page.

## Web page

Default: `http://127.0.0.1:8090`. Enable/address:

```ini
PRINTERWATCH_WEB=1
PRINTERWATCH_WEB_HOST=0.0.0.0
PRINTERWATCH_WEB_PORT=8090
```

The page is read-only and has no authentication. Do not expose it to the
internet; restrict access with a firewall/VPN.

The stock tab has **− / +** buttons and **Save**: stock can be edited directly
in the browser and changes are written to the stock history. Edits are allowed
from private networks only; set `PRINTERWATCH_WEB_EDIT_TOKEN` if the page should
also require a token.

## VM deployment (systemd)

Deployed on VM `10.1.1.235` (Ubuntu, printer network); Zabbix runs on the same VM.
Web page: `http://10.1.1.235:8090`.
Outbound access to printers over UDP/161 and to `api.telegram.org:443` is
required.

```bash
# from the repository root on the VM
sudo bash deploy/install.sh
sudo nano /etc/printerwatch/printerwatch.env   # token and chat_id
sudo systemctl restart printerwatch
systemctl status printerwatch
journalctl -u printerwatch -f
```

The script creates the `printerwatch` user, installs the package into a venv,
copies configs to `/etc/printerwatch`, the database to
`/var/lib/printerwatch` and enables the systemd unit. Re-running updates the
code without touching configs or the database.

### New Proxmox VM checklist

- Ubuntu 22.04/24.04 LTS, 1–2 vCPU, 1 GB RAM, 10 GB disk.
- Static IP in the printer network: currently `10.1.1.235/24`, gateway `10.1.1.1`,
  DNS `10.1.1.5`.
- Allow outbound: UDP/161 to `10.1.1.0/24`, TCP/443 to `api.telegram.org`.
- Open TCP/8090 only for the admin subnet (or not at all if CLI/Telegram is
  enough).
- Verify SNMP visibility from the VM:
  `/opt/printerwatch/.venv/bin/python -m printerwatch discover --subnet 10.1.1.0/24`
- Fill name/location: `printerwatch printer 10.1.1.67 --name ... --location ...`
  (or edit `/etc/printerwatch/printers.yaml` **before** the first
  `install.sh`).
- Reserve printer addresses via DHCP, otherwise IPs change and monitoring loses
  devices.
- Set up backups of `/var/lib/printerwatch/printerwatch.db`:
  `/opt/printerwatch/.venv/bin/python -m printerwatch backup /backup/printerwatch-$(date +%F).db`
  (safe while the service is running).

### Telegram: first run without chat_id

You may set only `TELEGRAM_BOT_TOKEN` and leave `TELEGRAM_CHAT_ID` empty. The
bot starts and replies with your `chat_id` to `/start`; put it into the env and
restart.

Paths in the unit file: code `/opt/printerwatch`, config `/etc/printerwatch`,
data `/var/lib/printerwatch`.

## Docker / docker-compose

```bash
cp .env.example .env                      # Telegram token and other settings
cp config/printers.example.yaml config/printers.yaml
docker compose up -d --build
docker compose logs -f printerwatch
```

- the image is built from `Dockerfile` (python:3.12-slim, non-root user);
- `config/` is mounted into `/config` read-only (the real `printers.yaml` never
  goes into the image — it is in `.dockerignore`);
- the database lives in the `printerwatch-data` volume (`/data`);
- on start the container runs `printerwatch init` idempotently;
- port `8090` is published on `127.0.0.1` only; put a reverse proxy
  (nginx/caddy) in front for remote access;
- the container needs UDP/161 to poll printers and TCP/80 for HP levels.

### Existing VM: container instead of systemd

If printerwatch was already installed on a VM by `deploy/install.sh` (code in
`/opt/printerwatch`, configs in `/etc/printerwatch`, database in
`/var/lib/printerwatch`), it can run in a container without copying data. Use
`deploy/docker-compose.vm.example.yml` as the compose file in a separate project
directory (for example `/srv/printerwatch`):

```bash
sudo systemctl disable --now printerwatch.service
sudo mkdir -p /srv/printerwatch
sudo cp deploy/docker-compose.vm.example.yml /srv/printerwatch/docker-compose.yml
# check user: "UID:GID" matches `id -u printerwatch`:`id -g printerwatch`
cd /srv/printerwatch
sudo docker compose up -d --build
sudo docker compose ps
sudo docker compose logs -f printerwatch
```

- `network_mode: host` keeps the same network layout: web UI on `:8090` and the
  Zabbix trapper at `127.0.0.1:10051`, with no port publishing;
- `user` is the host `printerwatch` UID:GID, and the existing files are bind
  mounted (`/var/lib/printerwatch:/data`,
  `/etc/printerwatch/printers.yaml:/config/printers.yaml:ro`, ...);
- environment comes from `/etc/printerwatch/printerwatch.env`; compose only
  overrides DB/config paths inside the container;
- host one-shot timers (`printerwatch-backup.timer`,
  `printerwatch-zabbix-sync.timer`) continue to work with the same files; keep
  `printerwatch.service` disabled so only one poller runs;
- update: sync code to `/opt/printerwatch` and run
  `sudo docker compose up -d --build` again.

## SNMPv3 (authPriv)

Along with v1/v2c, SNMPv3 (USM) is supported. Per-printer settings in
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

After editing the config run `printerwatch init` (a service restart picks the
parameters up from the database). Discovery (`discover`) still uses v2c
community only.

## HP toner levels (LEDM / EWS)

The standard Printer MIB returns `prtMarkerSuppliesLevel = -2` ("unknown") on
some HP models. In that case printerwatch (when `PRINTERWATCH_HP_WEB=1`, the
default) asks the printer's web server:

1. `GET /DevMgmt/ConsumableConfigDyn.xml` — newer LaserJet Pro/Enterprise
   (M428, M404, etc.), element `ConsumablePercentageLevelRemaining`. For
   refilled/non-genuine cartridges HP does not publish a percentage, so the
   level stays "unknown" (a printer limitation);
2. `GET /hp/device/supply_status.htm` (or `/hp/device/index.htm`) — legacy
   models (P2055/P2035): a `21%` cell in the cartridge row.

Network HTTP access to printers must be allowed. Disable with
`PRINTERWATCH_HP_WEB=0`.

## Architecture

```text
every N minutes
  SNMP GET/WALK ──> SQLite ──> Telegram (alerts, digest)
                      │
                      ├──> built-in web page :8090
                      └──> CLI reports
Telegram bot (long polling) ──> commands /status /stock /install /thread ...
```

A single `python -m printerwatch run` process contains the poller, notification
dispatcher, Telegram bot and HTTP server.

## USB printers: Windows agent

`deploy/win-agent/` is a small agent for PCs with USB printers attached (see
`deploy/win-agent/README.md`):

1. Enable the print service log (one-off, admin):
   `wevtutil sl Microsoft-Windows-PrintService/Operational /e:true`
2. Configure `agent.json`: Windows queue name → printer name/IP in printerwatch.
3. `python agent.py` — check; `python install-task.py` — Scheduled Task
   (runs every minute).

The agent reads print events (Event ID 307, "printed N pages"), accumulates an
absolute counter and posts it to `POST /api/ingest` (same permissions as the web
page: private network and/or `PRINTERWATCH_WEB_EDIT_TOKEN`). Queue statuses
("Out of paper", "Jammed", etc.) are attached every `status_interval` seconds.
USB printers then get pages, statuses and a cartridge estimate just like
network ones.

## Zabbix integration

printerwatch pushes printer metrics to Zabbix via **trapper** items
(zabbix-sender protocol, pure Python, TCP:10051) after every poll and after
receiving data from the Windows agent for USB printers.

The technical host name in Zabbix is the printer's `ip` field: an IP address
for network printers, or a code like `USB-03` for USB printers. The visible
host name is the printer name.

Metrics on each printer host:

| Key | Value |
| --- | --- |
| `printerwatch.online` | 1 — the network printer answers over SNMP or agent data arrives for a USB printer; 0 — otherwise |
| `printerwatch.status` | 0 — unavailable/offline, 1 — OK (idle), 2 — printing, 3 — warning or no SNMP response, 4 — error |
| `printerwatch.pages` | page counter |
| `printerwatch.uptime` | uptime in seconds (network printers, from sysUpTime) |
| `printerwatch.alerts` | number of active Printer MIB alerts (network printers) |
| `printerwatch.last_poll` | unix time of the last snapshot |
| `printerwatch.supply_low` | 1 if a supply (toner, ink, drum, developer) is ≤ `PRINTERWATCH_LOW_WARN` |
| `printerwatch.toner[<color>]` | percentage: `black`, `cyan`, `magenta`, `yellow`, `drum`, `developer`; for mono printers without a color the key is normalized to `toner[black]` |

On the summary host `printerwatch`:

| Key | Value |
| --- | --- |
| `printerwatch.printers_total` | total printers |
| `printerwatch.printers_online` | online printers |
| `printerwatch.low_supplies` | supplies with a low level |
| `printerwatch.events_open` | open alerts |
| `printerwatch.stock_low` | cartridge models that should be ordered |

Setup:

1. Set `PRINTERWATCH_ZABBIX=10.1.1.235:10051` in env (Zabbix runs on the same VM).
2. Create or update hosts, items and triggers from the printerwatch database:
   ```bash
   ZABBIX_PASSWORD=... python3 deploy/zabbix_sync.py
   ```
   The script is idempotent: it creates missing objects, updates and renames
   changed ones, and removes stale ones (for example, the old
   `toner[unknown]`). Re-running it is safe.

The script creates the `Printers` group, one host per printer (network and
USB), the summary host `printerwatch` and these triggers:

- "Принтер <name> (<ip>) офлайн" — `last(/<host>/printerwatch.online)=0`, Average;
- "Нет данных от <name> 20 минут" — `nodata(/<host>/printerwatch.online,20m)=1`, Warning
  (not created for USB hosts that have never received agent data);
- "Расходник (<color>) на <name> заканчивается" — `last(/<host>/printerwatch.toner[<color>])<15`, Warning;
- "Расходник (<color>) на <name> критичен" — `<5`, High;
- "Пора заказывать картриджи" on the summary host — `last(/printerwatch/printerwatch.stock_low)>0`, Warning.

On the VM, synchronization is driven by `printerwatch-zabbix-sync.timer`
(daily at ~03:30, `Persistent=true`); the unit
`printerwatch-zabbix-sync.service` runs
`/opt/printerwatch/.venv/bin/python /opt/printerwatch/deploy/zabbix_sync.py`
with `EnvironmentFile=/etc/printerwatch/printerwatch.env` and
`/etc/printerwatch/zabbix.env` (`ZABBIX_URL` defaults to
`http://127.0.0.1:8081/api_jsonrpc.php`, `ZABBIX_USER=Admin`,
`ZABBIX_PASSWORD=...`; the file is `root:root`, mode 600; see
`deploy/zabbix.env.example`). Manual run and logs:

```bash
sudo systemctl start printerwatch-zabbix-sync.service
journalctl -u printerwatch-zabbix-sync
```

Network SNMP hosts (switches, MikroTik) are added by
`deploy/zabbix_snmp_hosts.py` using "Generic by SNMP" templates etc.

The web page can be embedded into a Zabbix dashboard as a URL widget: enable
`?embed=1` mode and a same-origin nginx proxy at `/printerwatch/`.

## Backups

Every day at 03:00 (timer `printerwatch-backup.timer`, `Persistent=true`,
random delay up to 5 min) the script `/opt/printerwatch/deploy/backup.sh`
creates two archives in `/var/backups/printerwatch`:
`printerwatch-YYYY-MM-DD.db.gz` (SQLite via `python -m printerwatch backup`,
safe on a running service) and `zabbix-YYYY-MM-DD.sql.gz`
(`sudo -u postgres pg_dump zabbix | gzip`). Backups of each kind are kept for
14 days, file mode `640 root:printerwatch`.

Check: `systemctl list-timers printerwatch-backup.timer`,
`systemctl status printerwatch-backup.service`,
`journalctl -u printerwatch-backup.service -n 50 --no-pager`; manual run:
`sudo systemctl start printerwatch-backup.service`. The directory and retention
can be overridden with `BACKUP_DIR` and `RETENTION_DAYS` when running the
script manually.

## Limitations

- Some printers (certain Kyocera models, old HP models, refilled HP cartridges)
  report toner level neither via the standard Printer MIB nor via the web
  server. For them the estimate is based on the installed cartridge and page
  counter.
- SNMP must be enabled on printers (usually community `public`). v1/v2c and
  SNMPv3 (USM, authPriv/authNoPriv/noAuthNoPriv) are supported; discovery works
  over v2c only.
- Do not reuse the same Telegram bot for another polling service: `getUpdates`
  can be read by one process only.
- Kyocera alert codes are partially vendor-specific; the service reacts to
  standard codes and does not treat `powerUp`/`powerDown` as problems.
- Subnet scanning requires UDP/161 access to all addresses.

## Development

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

Tests also run with `pytest`; linter — `ruff check printerwatch tests`.

License: MIT (see `LICENSE`).
