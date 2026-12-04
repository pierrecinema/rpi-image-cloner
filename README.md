# 🫐 rpi-image-cloner

A web-based tool to clone and backup Raspberry Pi SD cards via SSH — with automated weekly schedules, boot-partition auto-fix, and a clean browser UI.

**DE:** Web-Tool zum Klonen und Backup von Raspberry Pi SD-Karten via SSH — mit automatischen Wochenplänen, Boot-Partition Auto-Fix und einer übersichtlichen Browser-Oberfläche.

![rpi-image-cloner Screenshot](screenshots/preview.png)

---

## How it works

1. The tool connects to your Raspberry Pi via SSH
2. Starts `rpi-clone` on the Pi (clones the running SD card to a backup card)
3. Automatically repairs `cmdline.txt` and `fstab` on the backup card (correct PARTUUID)
4. Re-creates the swap file on the backup card if `fstab` uses one (see [Swap file](#-swap-file))
5. Checks the finished copy **without rebooting** (boot ID, `fstab`, boot partition, swap file, content, `fsck`) — see [Verification](#-verification-after-every-backup)
6. Optionally sends **one** message with the result and the check results (Pushover / Telegram via openHAB) — see [Notifications](#-notifications-optional)
7. The backup card is directly bootable — no manual intervention needed

> **Portainer users:** The `docker-compose.yml` can be pasted directly as a stack in Portainer. The volume `rpi_cloner_data` stores the database persistently.

---

## ✨ Features

- **Automated backups** — weekly schedules via cron, runs while you sleep
- **Boot auto-fix** — automatically repairs `cmdline.txt` and `fstab` after clone (correct PARTUUID)
- **Progress monitoring** — live progress display with elapsed time and data copied
- **Automatic verification** — after every backup the copy is checked read-only (boot ID, `fstab`, boot partition, swap file, content, `fsck`); a backup only counts as successful if all checks pass
- **Swap file handling** — recreates a swap file that `rpi-clone` leaves out when `fstab` (and not `dphys-swapfile`) activates it
- **One notification** — a single message with the result *and* the check results, plus a daily "backup overdue" watchdog (optional, via openHAB)
- **SSH keepalive** — stable connections even for backups taking 2+ hours
- **Encrypted credentials** — SSH passwords stored with Fernet encryption
- **Multiple servers** — manage several Raspberry Pis from one interface

---

## 🧰 Stack

| Component | Technology |
|-----------|-----------|
| Backend | Python · FastAPI · Uvicorn |
| SSH | Paramiko |
| Scheduler | APScheduler |
| Clone engine | [rpi-clone](https://github.com/billw2/rpi-clone) (must be installed on target Pi) |
| Database | SQLite |
| Frontend | HTML · Jinja2 |
| Container | Docker |

---

## 🚀 Quick Start (Docker / Portainer)

### Option 1 — docker-compose

```yaml
version: '3.8'

services:
  rpi-image-cloner:
    image: rpi-image-cloner:latest
    container_name: rpi-image-cloner
    ports:
      - "8099:8000"
    volumes:
      - rpi_cloner_data:/app/data
    environment:
      - TZ=Europe/Zurich      # ← Change to your timezone
    restart: unless-stopped

volumes:
  rpi_cloner_data:
```

### Option 2 — Build from source

```bash
git clone https://github.com/pierrecinema/rpi-image-cloner.git
cd rpi-image-cloner
docker build -t rpi-image-cloner:latest .
docker compose up -d
```

Open **http://localhost:8099** in your browser.

---

## 📋 Step-by-step Setup Guide

### Step 1 — Enable SSH on your Raspberry Pi

If SSH is not already enabled:

```bash
sudo raspi-config
# → Interface Options → SSH → Enable
```

Or create an empty `ssh` file in the boot partition before first boot:

```bash
touch /boot/ssh
```

---

### Step 2 — Install rpi-clone on each Raspberry Pi

SSH into your Pi and run:

```bash
sudo wget https://raw.githubusercontent.com/billw2/rpi-clone/master/rpi-clone \
     -O /usr/local/sbin/rpi-clone
sudo chmod +x /usr/local/sbin/rpi-clone
```

Verify it works:

```bash
sudo rpi-clone --help
```

---

### Step 3 — Insert a backup SD card into the Pi

- Use a USB SD card adapter plugged into the Pi
- The backup card should be at least as large as the used space on your main card (does not need to be the same size)
- The card will appear as `/dev/sda` — verify with `lsblk`

```bash
lsblk
# You should see:
# mmcblk0   (your running SD card)
# sda       (your backup SD card via USB)
```

> ⚠️ All data on the backup card will be overwritten during the first backup.

---

### Step 4 — Deploy rpi-image-cloner with Docker

**Option A — docker-compose (recommended)**

Create a `docker-compose.yml`:

```yaml
version: '3.8'

services:
  rpi-image-cloner:
    image: rpi-image-cloner:latest
    container_name: rpi-image-cloner
    ports:
      - "8099:8000"
    volumes:
      - rpi_cloner_data:/app/data
    environment:
      - TZ=Europe/Zurich      # ← Change to your timezone
    restart: unless-stopped

volumes:
  rpi_cloner_data:
```

Build and start:

```bash
git clone https://github.com/pierrecinema/rpi-image-cloner.git
cd rpi-image-cloner
docker build -t rpi-image-cloner:latest .
docker compose up -d
```

**Option B — Portainer Stack**

1. Open Portainer → Stacks → Add Stack
2. Paste the `docker-compose.yml` above
3. Click **Deploy the stack**

---

### Step 5 — Open the web UI

Open **http://\<your-docker-host\>:8099** in your browser.

---

### Step 6 — Add your Raspberry Pi

1. Click **+ Pi hinzufügen** (Add Pi)
2. Enter a name, the Pi's IP address, SSH username and password
3. The device field defaults to `/dev/sda` — change only if your backup card appears elsewhere

---

### Step 7 — Run your first backup

1. Select your Pi from the sidebar
2. Click **Live** → **Backup starten**
3. Watch the live log and progress bar
4. When done, the backup card is fully bootable — no manual steps needed

The **Verlauf** (history) card shows 10 runs at a time; scroll inside the card to see older ones (up to 20).

---

### Step 8 — Set a weekly schedule (optional)

1. In the **Zeitplan** section, check **Automatisches Backup aktivieren**
2. Select the weekday and time
3. Click **Zeitplan speichern**

The backup will now run automatically every week at the chosen time.

> Up to v1.19.3 weekly runs started **one day later** than the selected weekday (APScheduler counts from Monday = 0, crontab from Sunday = 0). Since v1.19.4 the selected day is the day it runs; stored schedules need no change.

---

## ✅ Verification after every backup

After the copy has finished, the tool checks the backup card **read-only and without rebooting**. A run is only marked `success` if no check fails; otherwise it is marked `error` (the card is still written, but you are told it is not trustworthy).

| Check | What is verified |
|-------|------------------|
| Partitions | `sda1` is `vfat`, `sda2` is `ext4`, both have a PARTUUID |
| Boot ID (`cmdline.txt`) | `root=PARTUUID=` points to the backup card's root partition |
| `fstab` | the `/` and `/boot/firmware` entries point to the backup card's partitions |
| Boot partition | kernel, `config.txt`, `cmdline.txt` exist; file names and sizes equal the running Pi's `/boot/firmware` |
| Swap file | if `fstab` names a swap *file*: it exists, has a swap signature and about the same size as on the source (otherwise "not applicable") |
| Content | hostname equals the source; used space is within ±15 % of the source (swap file of the source replaced by the one on the copy) |
| File systems | `e2fsck -fn` (ext4) and `fsck.vfat -n` (read-only, runs on the backup card, not on the running system) |

Notes:
- The `fsck` step takes a few minutes. Disable it with the setting `verify_fsck=0` (see below).
- Only a real boot proves a backup. These checks cover the usual reasons why a clone does not start; do one real boot test after setting up, then rely on the checks.
- `rpi-clone -f` (used here) **re-initializes the backup card on every run**: during the copy there is no valid backup. If the Pi crashes in this window you have no backup — use the overdue watchdog below.

---

## 🧷 Swap file

`rpi-clone` deliberately **leaves out the swap file** (`/etc/dphys-swapfile` → "it regenerates at boot"). That is correct if the `dphys-swapfile` service creates it again at every start. If your Pi activates a swap *file* through `/etc/fstab` instead (`/var/swap none swap sw 0 0`, service `dphys-swapfile` disabled), nothing recreates it and the clone starts without that swap file.

After each backup the tool therefore looks at the backup's `/etc/fstab`; if it names a swap file that is missing, it creates it (same size as on the source, limited to 16 GiB, only if enough space is left), sets mode `600` and runs `mkswap`. Systems using `dphys-swapfile` are not affected: nothing is changed.

Log lines: `[POST-FIX] Swap-Datei … fehlt … lege … an` / `[POST-FIX] Swap-Datei angelegt`.

---

## 🔔 Notifications (optional)

The tool can send **one message per backup** that contains the result and all check results. It does not talk to Pushover or Telegram itself — it posts the text to an openHAB item, and an openHAB rule forwards it. That way no tokens are copied into the cloner.

**Settings** (table `settings` in `cloner.db`, or environment variables in upper case):

| Key / variable | Meaning | Default |
|----------------|---------|---------|
| `notify_openhab_url` / `NOTIFY_OPENHAB_URL` | e.g. `http://192.168.1.201:7070` — empty = notifications off | empty |
| `notify_openhab_item` / `NOTIFY_OPENHAB_ITEM` | String item that receives the text | `Backup_Meldung` |
| `notify_openhab_token` / `NOTIFY_OPENHAB_TOKEN` | optional openHAB API token (only if anonymous access is off) | empty |
| `verify_fsck` / `VERIFY_FSCK` | `0` skips the `fsck` step | `1` |

Set them for a running container, for example:

```bash
docker exec rpi-image-cloner python -c "
import sqlite3; c=sqlite3.connect('/app/data/cloner.db')
c.execute(\"INSERT OR REPLACE INTO settings(key,value) VALUES('notify_openhab_url','http://192.168.1.201:7070')\"); c.commit()"
```

**openHAB side** (see the folder [`openhab/`](openhab/)):
1. Create the item from `openhab/Backup_Meldung.item` (`String Backup_Meldung`).
2. Create a rule from `openhab/backup-meldung-senden.js` (trigger: *Backup_Meldung received a command*). It sends the first line as the title and the rest as text to Pushover **and** Telegram.
3. Optional but recommended: create a rule from `openhab/backup-ueberfaellig-pruefen.js` (trigger: daily 08:30). It asks the cloner API and messages you if a backup is overdue (weekly: older than 9 days; daily: older than 2 days), has been "running" for more than 4 hours, or the cloner is unreachable. A message after the backup cannot arrive if the Pi hangs — this watchdog covers that.

Example message:

```
✅ Backup Docker Server (OpenHAB)
Backup erfolgreich und geprüft (30 Min)
✅ Partitionen: /dev/sda1: vfat, /dev/sda2: ext4
✅ Start-Kennung (cmdline.txt): root=PARTUUID=2cee7a65-02
✅ fstab (Root/Boot): / → PARTUUID=2cee7a65-02, boot → PARTUUID=2cee7a65-01
✅ Boot-Partition: Kernel/Konfiguration vorhanden, Abweichungen zur Quelle: 0
✅ Swap-Datei: /var/swap: 4096 MiB, Typ swap (Quelle 4096 MiB)
✅ Inhalt: Hostname DockerServer, Belegung 32.0 GB von erwartet 32.0 GB
✅ Dateisysteme (fsck, nur lesend): ext4 Exit 0, vfat Exit 0
```

---

## ⚙️ Troubleshooting

| Problem | Solution |
|---------|----------|
| Backup card not detected | Run `lsblk` on the Pi — if no `sda`, the USB adapter is not connected |
| SSH connection refused | Make sure SSH is enabled on the Pi (`sudo systemctl status ssh`) |
| rpi-clone not found | Repeat Step 2 — verify with `which rpi-clone` |
| `/mnt/clone` busy error | A previous backup is still running — wait or reboot the Pi |
| Backup card not booting | Run a new backup — the auto-fix will repair `cmdline.txt` and `fstab`; check the `[PRÜFUNG]` lines in the log |
| Backup marked `error` although the copy finished | One of the verification checks failed — see the `[PRÜFUNG] ❌` line(s) in the log |
| No notification arrives | Check `notify_openhab_url`; look for `[MELDUNG]` in the backup log; check that the openHAB rule exists and the item name matches |
| Clone starts without swap | Check the log for `Swap-Datei`; your `fstab` must name the swap file (not a partition) |
| Pi becomes very slow or hangs during the copy | The copy reads the whole card. Lower its I/O priority (note: `ionice` has no effect with the `mq-deadline` scheduler — use `bfq` or a cgroup `IOReadBandwidthMax`), and avoid running it together with `fstrim` |

---

## 🔐 Security

- SSH passwords are encrypted with [Fernet](https://cryptography.io/en/latest/fernet/) before storage
- The database (`cloner.db`) is stored in a Docker volume and never exposed
- No credentials are hardcoded in the source code

---

## 📁 Project Structure

```
rpi-image-cloner/
├── main.py          # FastAPI app, routes
├── ssh_backup.py    # SSH backup logic, POST-FIX boot repair
├── scheduler.py     # APScheduler weekly jobs
├── database.py      # SQLite helpers, credential encryption
├── openhab/         # optional notification item and rules for openHAB
├── requirements.txt
├── templates/
│   └── index.html   # Web UI
├── Dockerfile
└── docker-compose.yml
```

---

## 🇩🇪 Deutsch

**rpi-image-cloner** ist ein selbst gehostetes Web-Tool zum automatischen Backup von Raspberry Pi SD-Karten über SSH.

**Funktionsweise:**
1. Tool verbindet sich per SSH mit dem Raspberry Pi
2. Startet `rpi-clone` auf dem Pi (klont die laufende SD-Karte auf eine Backup-Karte)
3. Repariert automatisch `cmdline.txt` und `fstab` auf der Backup-Karte (korrekte PARTUUID)
4. Legt die Swap-Datei auf der Backup-Karte neu an, falls `fstab` eine Swap-Datei nutzt
5. Prüft die fertige Kopie **ohne Neustart** (Start-Kennung, `fstab`, Boot-Partition, Swap-Datei, Inhalt, `fsck`). Nur wenn alles besteht, gilt das Backup als erfolgreich
6. Schickt optional **eine** Meldung mit Ergebnis und Prüfergebnissen (Pushover und Telegram über openHAB)
7. Die Backup-Karte ist direkt bootfähig — kein manueller Eingriff nötig

**Swap-Datei:** `rpi-clone` lässt die Swap-Datei bewusst weg, weil sie bei Standardsystemen vom Dienst `dphys-swapfile` neu angelegt wird. Wird der Swap bei dir stattdessen über `/etc/fstab` eingebunden (`dphys-swapfile` aus), fehlt die Datei in der Kopie. Der Cloner legt sie dann selbst an (gleiche Größe wie auf der Quelle, maximal 16 GiB, nur bei genug Platz).

**Prüfung und Meldung:** siehe die englischen Abschnitte *Verification after every backup* und *Notifications*. Wichtig: `rpi-clone -f` legt die Backup-Karte bei **jedem** Lauf neu an. Während der Kopie gibt es also kein gültiges Backup. Die tägliche Überwachung (`openhab/backup-ueberfaellig-pruefen.js`) meldet, wenn ein Backup überfällig ist oder hängt, auch dann, wenn der Pi gar keine Meldung mehr schicken kann.

**Für Portainer-Nutzer:** Das `docker-compose.yml` kann direkt als Stack in Portainer eingefügt werden. Volume `rpi_cloner_data` speichert die Datenbank persistent.

---

## 📄 License

MIT
