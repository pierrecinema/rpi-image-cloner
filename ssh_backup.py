import os
import urllib.request
import paramiko
import threading
import queue
from datetime import datetime
from database import get_db, decrypt_password

# pi_id -> {queue, backup_id, status, started_at, thread}
active_backups: dict = {}

# pi_id -> queue (for verify streams)
active_verifies: dict = {}


def run_backup(pi_id: int, safe_mode: bool = False):
    if pi_id in active_backups:
        return False, "Backup läuft bereits"

    conn = get_db()
    pi = conn.execute("SELECT * FROM pis WHERE id=?", (pi_id,)).fetchone()
    conn.close()
    if not pi:
        return False, "Pi nicht gefunden"

    conn = get_db()
    cursor = conn.execute(
        "INSERT INTO backups (pi_id, started_at, status) VALUES (?, ?, 'running')",
        (pi_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    )
    backup_id = cursor.lastrowid
    conn.commit()
    conn.close()

    log_queue = queue.Queue()
    active_backups[pi_id] = {
        'queue': log_queue,
        'backup_id': backup_id,
        'status': 'running',
        'started_at': datetime.now(),
    }

    t = threading.Thread(target=_backup_worker, args=(pi_id, backup_id, dict(pi), safe_mode, log_queue), daemon=True)
    t.start()
    active_backups[pi_id]['thread'] = t
    return True, backup_id


def _ensure_source_boot(ssh, password, log):
    """Haengt /boot/firmware des laufenden Systems wieder ein, falls es waehrend des Klonens ausgehaengt wurde."""
    # rpi-clone uebertraegt kurz die Disk-ID der Quelle aufs Ziel, systemd haengt dabei teils die Boot-Partition aus.
    # Eingehaengt wird ueber das Geraet der Root-Disk, nicht ueber PARTUUID, die in diesem Moment doppelt sein kann.
    out = _exec_out(ssh, password,
        "if awk '$1 !~ /^#/ && $2==\"/boot/firmware\"' /etc/fstab | grep -q . "
        "&& ! mountpoint -q /boot/firmware; then "
        "systemctl daemon-reload; r=$(findmnt -no SOURCE /); "
        "mount \"${r%[0-9]}1\" /boot/firmware && echo BOOT_NEU || echo BOOT_FEHLER; fi")
    if 'BOOT_NEU' in out:
        log(f"[{_ts()}] [HINWEIS] /boot/firmware war ausgehängt — wieder eingehängt")
    elif 'BOOT_FEHLER' in out:
        log(f"[{_ts()}] [WARNUNG] /boot/firmware ist ausgehängt und liess sich nicht einhängen: {out[-200:]}")


def _progress_monitor(pi, password, log_queue, stop_event, started_at, log):
    """Separate SSH connection to monitor backup progress every 15s."""
    try:
        ssh2 = _connect(pi, password)
    except Exception:
        return

    # Total USED space on source — read once upfront
    try:
        raw = _exec_out(ssh2, password, "df / | tail -1 | awk '{print $3}'").strip()
        source_used_kb = int(raw)
    except Exception:
        ssh2.close()
        return

    def fmt_kb(kb):
        if kb >= 1024 * 1024:
            return f"{kb / 1024 / 1024:.1f} GB"
        if kb >= 1024:
            return f"{kb / 1024:.0f} MB"
        return f"{kb} KB"

    # Detect device number of / to distinguish from /mnt/clone
    try:
        root_dev = _exec_out(ssh2, password,
                             "stat -c %d / 2>/dev/null").strip()
    except Exception:
        root_dev = ""

    while not stop_event.is_set():
        stop_event.wait(15)
        if stop_event.is_set():
            break
        try:
            elapsed = (datetime.now() - started_at).total_seconds()
            elapsed_m = int(elapsed // 60)
            elapsed_s = int(elapsed % 60)

            _ensure_source_boot(ssh2, password, log)

            # Check /mnt/clone is a DIFFERENT filesystem than /
            clone_dev = _exec_out(ssh2, password,
                                  "stat -c %d /mnt/clone 2>/dev/null").strip()
            if not clone_dev or clone_dev == root_dev:
                log_queue.put(
                    f"[FORTSCHRITT] Laufzeit: {elapsed_m}:{elapsed_s:02d} — Vorbereitung..."
                )
                continue

            # Used space on clone partition
            clone_raw = _exec_out(ssh2, password,
                                  "df /mnt/clone | tail -1 | awk '{print $3}'").strip()
            if not clone_raw or not clone_raw.isdigit():
                continue
            clone_used_kb = int(clone_raw)

            pct = min(99, int(clone_used_kb / source_used_kb * 100)) if source_used_kb > 0 else 0

            eta_str = "—"
            if pct > 5:
                remaining_pct = 100 - pct
                if pct < 99:
                    rate = pct / elapsed  # pct per second
                    remaining_secs = remaining_pct / rate if rate > 0 else 0
                    eta_str = f"{int(remaining_secs // 60)} Min {int(remaining_secs % 60)} Sek"

            bar_filled = pct // 5
            bar = "█" * bar_filled + "░" * (20 - bar_filled)

            line = (
                f"[FORTSCHRITT] {pct}% ▕{bar}▏ "
                f"{fmt_kb(clone_used_kb)} / {fmt_kb(source_used_kb)} — "
                f"Laufzeit: {elapsed_m}:{elapsed_s:02d} — ETA: {eta_str}"
            )
            log_queue.put(line)
        except Exception:
            pass

    try:
        ssh2.close()
    except Exception:
        pass


def _ensure_swapfile(ssh, password, root_mnt, log):
    """Legt eine in /etc/fstab eingetragene Swap-Datei auf der Zielkarte an, falls sie fehlt.

    rpi-clone schliesst die Swap-Datei aus und verlaesst sich darauf, dass dphys-swapfile sie beim
    Start neu anlegt. Wird der Swap stattdessen ueber fstab eingebunden (dphys-swapfile aus), fehlt
    die Datei in der Kopie. Dann wuerde die Kopie ohne Swap-Datei starten."""
    try:
        swap_path = _exec_out(ssh, password,
            "awk '$3==\"swap\" && substr($1,1,1)==\"/\" && substr($1,1,5)!=\"/dev/\" {print $1; exit}' "
            f"{root_mnt}/etc/fstab 2>/dev/null").strip()
        if not swap_path:
            return
        target = f"{root_mnt}{swap_path}"
        if _exec_out(ssh, password, f"test -s {target} && echo ja || echo nein").strip() == 'ja':
            log(f"[POST-FIX] Swap-Datei {swap_path} vorhanden")
            return
        size_b = _exec_out(ssh, password, f"stat -c %s {swap_path} 2>/dev/null").strip()
        size_mb = int(size_b) // (1024 * 1024) if size_b.isdigit() and int(size_b) > 0 else 4096
        size_mb = max(256, min(size_mb, 16384))
        free_mb = _exec_out(ssh, password, f"df -m --output=avail {root_mnt} | tail -1").strip()
        if not free_mb.isdigit() or int(free_mb) < size_mb + 2048:
            log(f"[POST-FIX] Swap-Datei {swap_path} fehlt, aber zu wenig Platz ({free_mb} MB frei) — nicht angelegt")
            return
        log(f"[POST-FIX] Swap-Datei {swap_path} fehlt (rpi-clone schliesst sie aus) — lege {size_mb} MiB an...")
        _exec_out(ssh, password, f"mkdir -p $(dirname {target})")
        _exec_out(ssh, password, f"dd if=/dev/zero of={target} bs=1M count={size_mb} conv=fsync 2>/dev/null")
        _exec_out(ssh, password, f"chmod 600 {target}; chown root:root {target}")
        out = _exec_out(ssh, password, f"mkswap {target} 2>&1 | head -2")
        log(f"[POST-FIX] Swap-Datei angelegt ({size_mb} MiB): {out.splitlines()[0] if out else 'ok'}")
    except Exception as e:
        log(f"[POST-FIX] Swap-Datei: Fehler {e}")


def _setting(key, default=''):
    """Liest eine Einstellung aus der settings-Tabelle, sonst aus der Umgebungsvariable (KEY in Grossbuchstaben)."""
    try:
        conn = get_db()
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        conn.close()
        if row and row['value'] not in (None, ''):
            return row['value']
    except Exception:
        pass
    return os.environ.get(key.upper(), default)


def _verify_clone(ssh, password, device, log):
    """Prueft die fertige Kopie, ohne neu zu starten (Quelle ist der laufende Pi).

    Gibt eine Liste (Name, ok, Detail) zurueck. ok=True: bestanden, ok=False: Fehler,
    ok=None: nicht pruefbar (zaehlt nicht als Fehler). Die Kopie wird nur lesend eingehaengt."""
    results = []

    def add(name, ok, detail=''):
        results.append((name, ok, detail))
        mark = '✅' if ok else ('❌' if ok is False else '➖')
        log(f"[PRÜFUNG] {mark} {name}" + (f" — {detail}" if detail else ''))

    part1, part2 = _part(device, 1), _part(device, 2)
    vb, vr = '/tmp/_vfy_boot', '/tmp/_vfy_root'

    def blk(dev, field):
        return _exec_out(ssh, password, f"blkid -o value -s {field} {dev} 2>/dev/null").strip()

    def fstab_dev(mountpoint):
        return _exec_out(ssh, password,
            f"awk '$1 !~ /^#/ && $2==\"{mountpoint}\" {{print $1; exit}}' {vr}/etc/fstab 2>/dev/null").strip()

    try:
        _exec_out(ssh, password, "sync; sleep 2")
        t1, t2 = blk(part1, 'TYPE'), blk(part2, 'TYPE')
        u1, u2 = blk(part1, 'PARTUUID'), blk(part2, 'PARTUUID')
        add('Partitionen', t1 == 'vfat' and t2 == 'ext4' and bool(u1) and bool(u2),
            f"{part1}: {t1 or '?'}, {part2}: {t2 or '?'}")

        _exec_out(ssh, password,
            f"mkdir -p {vb} {vr}; umount {vb} {vr} 2>/dev/null; "
            f"mount -o ro,noexec,nosuid {part1} {vb}; mount -o ro,noexec,nosuid {part2} {vr}")
        mounted = _exec_out(ssh, password,
            f"mountpoint -q {vb} && mountpoint -q {vr} && echo ja || echo nein").strip() == 'ja'
        if not mounted:
            add('Kopie einhängbar', False, 'Partitionen konnten nicht lesend eingehängt werden')
            return results

        # 1) Start-Kennung: cmdline.txt zeigt auf die Root-Partition der Kopie
        cmdline = _exec_out(ssh, password, f"cat {vb}/cmdline.txt 2>/dev/null").strip()
        add('Start-Kennung (cmdline.txt)', bool(u2) and f"root=PARTUUID={u2}" in cmdline,
            f"root=PARTUUID={u2}" if u2 else 'keine PARTUUID')

        # 2) fstab: Boot- und Root-Eintrag zeigen auf die Partitionen der Kopie
        def matches(entry, part, partuuid):
            if not entry:
                return False
            if entry.startswith('PARTUUID='):
                return entry == f"PARTUUID={partuuid}"
            if entry.startswith('UUID='):
                return entry == f"UUID={blk(part, 'UUID')}"
            return entry == part
        root_e = fstab_dev('/')
        boot_e = fstab_dev('/boot/firmware') or fstab_dev('/boot')
        add('fstab (Root/Boot)', matches(root_e, part2, u2) and matches(boot_e, part1, u1),
            f"/ → {root_e or '?'}, boot → {boot_e or '?'}")

        # 3) Boot-Partition: Dateien wie auf dem laufenden System, Kernel und Konfiguration vorhanden
        have = _exec_out(ssh, password,
            f"ls {vb}/kernel*.img >/dev/null 2>&1 && test -s {vb}/config.txt && test -s {vb}/cmdline.txt && echo ja || echo nein").strip()
        diff_n = _exec_out(ssh, password,
            f"diff <(cd /boot/firmware && find . -type f -printf '%P %s\\n' | sort) "
            f"<(cd {vb} && find . -type f -printf '%P %s\\n' | sort) | grep -c '^[<>]'").strip()
        add('Boot-Partition', have == 'ja' and diff_n == '0',
            f"Kernel/Konfiguration {'vorhanden' if have == 'ja' else 'FEHLT'}, Abweichungen zur Quelle: {diff_n or '?'}")

        # 4) Swap-Datei (nur wenn fstab eine Datei als Swap nennt)
        swap_path = _exec_out(ssh, password,
            "awk '$3==\"swap\" && substr($1,1,1)==\"/\" && substr($1,1,5)!=\"/dev/\" {print $1; exit}' "
            f"{vr}/etc/fstab 2>/dev/null").strip()
        swap_src_kb = 0
        swap_dst_kb = 0
        if swap_path:
            sz = _exec_out(ssh, password, f"stat -c %s {swap_path} 2>/dev/null").strip()
            swap_src_kb = int(sz) // 1024 if sz.isdigit() else 0
            dst = _exec_out(ssh, password, f"stat -c %s {vr}{swap_path} 2>/dev/null").strip()
            swap_dst_kb = int(dst) // 1024 if dst.isdigit() else 0
            kind = _exec_out(ssh, password, f"blkid -o value -s TYPE {vr}{swap_path} 2>/dev/null").strip()
            dst_mb = int(dst) // (1024 * 1024) if dst.isdigit() else 0
            src_mb = swap_src_kb // 1024
            add('Swap-Datei', kind == 'swap' and dst_mb >= max(256, int(src_mb * 0.9)),
                f"{swap_path}: {dst_mb} MiB, Typ {kind or 'keine Swap-Signatur'} (Quelle {src_mb} MiB)")
        else:
            add('Swap-Datei', None, 'kein Datei-Swap in fstab (z. B. dphys-swapfile legt sie beim Start an)')

        # 5) Inhalt: Hostname und Belegung passen zur Quelle
        h_src = _exec_out(ssh, password, "cat /etc/hostname 2>/dev/null").strip()
        h_dst = _exec_out(ssh, password, f"cat {vr}/etc/hostname 2>/dev/null").strip()
        used_src = _exec_out(ssh, password, "df -k / | tail -1 | awk '{print $3}'").strip()
        used_dst = _exec_out(ssh, password, f"df -k {vr} | tail -1 | awk '{{print $3}}'").strip()
        content_ok, detail = None, ''
        if used_src.isdigit() and used_dst.isdigit():
            # Erwartung: Belegung der Quelle ohne deren Swap-Datei, plus die Swap-Datei, die die Kopie hat
            expect = max(1, int(used_src) - swap_src_kb + swap_dst_kb)
            ratio = int(used_dst) / expect
            content_ok = h_src == h_dst and 0.85 <= ratio <= 1.15
            detail = f"Hostname {h_dst or '?'}, Belegung {int(used_dst) / 1024 / 1024:.1f} GB von erwartet {expect / 1024 / 1024:.1f} GB"
        add('Inhalt', content_ok, detail)

        # 6) Dateisysteme pruefen (nur lesend, auf der Backup-Karte, nicht auf dem laufenden System)
        _exec_out(ssh, password, f"umount {vb} {vr} 2>/dev/null; true")
        if _setting('verify_fsck', '1') != '0':
            ext = _exec_out(ssh, password, f"timeout 1500 e2fsck -fn {part2} >/dev/null 2>&1; echo $?").strip()
            fat = _exec_out(ssh, password, f"timeout 300 fsck.vfat -n {part1} >/dev/null 2>&1; echo $?").strip()
            add('Dateisysteme (fsck, nur lesend)', ext == '0' and fat == '0', f"ext4 Exit {ext}, vfat Exit {fat}")
        else:
            add('Dateisysteme (fsck, nur lesend)', None, 'deaktiviert (verify_fsck=0)')
    except Exception as e:
        add('Prüfung', False, f"Fehler bei der Prüfung: {e}")
    finally:
        try:
            _exec_out(ssh, password, f"umount {vb} {vr} 2>/dev/null; true")
        except Exception:
            pass
    return results


def _notify(pi, status, duration, results, hint, log):
    """Schickt EINE Meldung (Ergebnis + Pruefung) an openHAB. openHAB leitet sie an Pushover und Telegram weiter.

    Einstellungen (Tabelle settings oder Umgebungsvariable): notify_openhab_url (leer = aus),
    notify_openhab_item (Standard Backup_Meldung), notify_openhab_token (optional)."""
    url = (_setting('notify_openhab_url', '') or '').rstrip('/')
    if not url:
        return
    item = _setting('notify_openhab_item', 'Backup_Meldung')
    token = _setting('notify_openhab_token', '')
    try:
        icon = {'success': '✅', 'cancelled': '⛔'}.get(status, '❌')
        head = {'success': 'Backup erfolgreich und geprüft',
                'cancelled': 'Backup abgebrochen'}.get(status, 'Backup FEHLGESCHLAGEN oder Prüfung nicht bestanden')
        lines = [f"{icon} Backup {pi['name']}", f"{head} ({max(0, duration) // 60} Min)"]
        for name, ok, detail in results:
            mark = '✅' if ok else ('❌' if ok is False else '➖')
            lines.append(f"{mark} {name}" + (f": {detail}" if detail else ''))
        if status != 'success' and hint:
            lines.append(f"Hinweis: {hint}")
        body = "\n".join(lines).encode('utf-8')
        headers = {'Content-Type': 'text/plain; charset=utf-8', 'Accept': 'application/json'}
        if token:
            headers['Authorization'] = f"Bearer {token}"
        req = urllib.request.Request(f"{url}/rest/items/{item}", data=body, method='POST', headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            log(f"[MELDUNG] an openHAB gesendet (HTTP {r.status})")
    except Exception as e:
        log(f"[MELDUNG] konnte nicht gesendet werden: {e}")


def _fix_boot(ssh, password, device, log):
    """Post-backup fix: ensure boot partition has files and cmdline.txt has correct PARTUUID."""
    try:
        part1 = _part(device, 1)
        part2 = _part(device, 2)

        partuuid = _exec_out(ssh, password,
            f"blkid {part2} | grep -o 'PARTUUID=\"[^\"]*\"' | cut -d'\"' -f2").strip()
        if not partuuid:
            log(f"[POST-FIX] PARTUUID von {part2} nicht gefunden — übersprungen")
            return

        # Let USB device finish any pending writes from rpi-clone
        _exec_out(ssh, password, f"sync; sleep 3; blockdev --flushbufs {device} 2>/dev/null; true")

        _exec_out(ssh, password, "mkdir -p /tmp/_bootfix")
        _exec_out(ssh, password, f"umount /tmp/_bootfix 2>/dev/null; true")
        _exec_out(ssh, password, f"mount {part1} /tmp/_bootfix")

        used_kb = _exec_out(ssh, password,
            "df /tmp/_bootfix | tail -1 | awk '{print $3}'").strip()
        boot_empty = int(used_kb) < 1024 if used_kb.isdigit() else True

        if boot_empty:
            # Source is always the running Pi's boot partition (mmcblk0p1)
            src = _exec_out(ssh, password,
                "lsblk -no PATH,MOUNTPOINT | awk '$2==\"/boot/firmware\"{print $1}'").strip() or "/dev/mmcblk0p1"
            log(f"[POST-FIX] Boot-Partition leer — dd {src} → {part1}...")
            _exec_out(ssh, password, f"umount /tmp/_bootfix 2>/dev/null; true")
            _exec_out(ssh, password, f"dd if={src} of={part1} bs=4M")
            _exec_out(ssh, password, f"sync; sleep 2; blockdev --flushbufs {device} 2>/dev/null; true")
            _exec_out(ssh, password, f"mount {part1} /tmp/_bootfix")
            log(f"[POST-FIX] Boot-Dateien kopiert")

        # Fix PARTUUID in cmdline.txt
        current = _exec_out(ssh, password, "cat /tmp/_bootfix/cmdline.txt 2>/dev/null").strip()
        if f"root=PARTUUID={partuuid}" in current:
            log(f"[POST-FIX] cmdline.txt bereits korrekt (PARTUUID={partuuid})")
        else:
            _exec_out(ssh, password,
                f"sed -i 's/root=PARTUUID=[^ ]*/root=PARTUUID={partuuid}/' /tmp/_bootfix/cmdline.txt")
            log(f"[POST-FIX] cmdline.txt korrigiert → root=PARTUUID={partuuid}")

        # Fix fstab on root partition (part2)
        _exec_out(ssh, password, "mkdir -p /tmp/_rootfix")
        _exec_out(ssh, password, f"umount /tmp/_rootfix 2>/dev/null; true")
        _exec_out(ssh, password, f"mount {part2} /tmp/_rootfix")
        part1_uuid = _exec_out(ssh, password,
            f"blkid {part1} | grep -o 'PARTUUID=\"[^\"]*\"' | cut -d'\"' -f2").strip()
        fstab_content = _exec_out(ssh, password, "cat /tmp/_rootfix/etc/fstab 2>/dev/null").strip()
        if part1_uuid and part1_uuid in fstab_content and partuuid in fstab_content:
            log(f"[POST-FIX] fstab bereits korrekt")
        else:
            _exec_out(ssh, password,
                f"sed -i 's/PARTUUID=[a-f0-9-]*/PARTUUID={part1_uuid}/1' /tmp/_rootfix/etc/fstab")
            _exec_out(ssh, password,
                f"sed -i 's/PARTUUID=[a-f0-9-]*/PARTUUID={partuuid}/2' /tmp/_rootfix/etc/fstab")
            log(f"[POST-FIX] fstab korrigiert → {part1_uuid} / {partuuid}")

        # Swap-Datei der Quelle auf der Zielkarte sicherstellen (siehe _ensure_swapfile)
        _ensure_swapfile(ssh, password, "/tmp/_rootfix", log)

        _exec_out(ssh, password, f"umount /tmp/_rootfix 2>/dev/null; true")

        _exec_out(ssh, password, "sync")
        _exec_out(ssh, password, "umount /tmp/_bootfix 2>/dev/null; true")
    except Exception as e:
        log(f"[POST-FIX] Fehler: {e}")
        try:
            _exec_out(ssh, password, "sync; umount /tmp/_bootfix 2>/dev/null; true")
        except Exception:
            pass


def _backup_worker(pi_id, backup_id, pi, safe_mode, log_queue):
    password = decrypt_password(pi['password'])

    def log(msg):
        log_queue.put(msg)
        conn = get_db()
        conn.execute("UPDATE backups SET log = log || ? WHERE id=?", (msg + '\n', backup_id))
        conn.commit()
        conn.close()

    started_at = active_backups[pi_id]['started_at']
    stop_monitor = threading.Event()
    monitor_thread = threading.Thread(
        target=_progress_monitor,
        args=(pi, password, log_queue, stop_monitor, started_at, log),
        daemon=True
    )
    monitor_thread.start()

    status = 'error'
    results = []   # Ergebnisse der Pruefung der fertigen Kopie
    hint = ''      # kurzer Hinweis fuer die Meldung bei Fehlern
    try:
        ssh = _connect(pi, password)
        log(f"[{_ts()}] Verbunden mit {pi['ip']}")

        if safe_mode:
            log(f"[{_ts()}] Stoppe Docker Container...")
            _exec(ssh, password, "docker stop $(docker ps -q) 2>/dev/null; true", log)

        excludes = pi.get('excludes') or ''
        exclude_args = ''
        for ex in excludes.splitlines():
            ex = ex.strip()
            if ex:
                exclude_args += f' --exclude="{ex}"'

        device = pi.get('backup_device') or '/dev/sda'
        _exec(ssh, password, 'mountpoint -q /boot/firmware || mount /boot/firmware 2>/dev/null; true', lambda x: None)
        cmd = f'ionice -c3 nice -n 19 sudo -S rpi-clone {device} -U -f{exclude_args} 2>&1'

        log(f"[{_ts()}] Starte rpi-clone → {device}")
        log("=" * 50)

        chan = ssh.get_transport().open_session()
        chan.get_pty()
        chan.exec_command(f'echo {_sq(password)} | {cmd}')
        active_backups[pi_id]['chan'] = chan

        buf = b''
        clone_output = []
        while True:
            try:
                chunk = chan.recv(4096)
            except Exception:
                chunk = b''
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                decoded = line.decode('utf-8', errors='replace').rstrip()
                clone_output.append(decoded)
                log(decoded)

        if buf:
            decoded = buf.decode('utf-8', errors='replace').rstrip()
            clone_output.append(decoded)
            log(decoded)

        cancelled = active_backups.get(pi_id, {}).get('cancel', False)

        # Vor Nachbearbeitung und Pruefung, auch bei Abbruch: Quelle wieder vollstaendig
        try:
            _ensure_source_boot(ssh, password, log)
        except Exception as e:
            log(f"[{_ts()}] [WARNUNG] Boot-Partition der Quelle nicht prüfbar: {e}")

        if cancelled:
            try:
                ssh_kill = _connect(pi, password)
                _exec_out(ssh_kill, password, "sudo pkill -f rpi-clone 2>/dev/null; true")
                ssh_kill.close()
            except Exception:
                pass
            log(f"[{_ts()}] Backup abgebrochen")
            status = 'cancelled'
        else:
            exit_code = chan.recv_exit_status()
            clone_aborted = any('Aborting' in l or 'could not unmount' in l for l in clone_output)

            if safe_mode:
                log(f"[{_ts()}] Starte Docker Container...")
                _exec(ssh, password, "docker start $(docker ps -a -q) 2>/dev/null; true", log)

            verified = False
            if exit_code == 0 and not clone_aborted:
                _fix_boot(ssh, password, device, log)
                log(f"[{_ts()}] Prüfe die fertige Kopie (ohne Neustart, nur lesend)...")
                results = _verify_clone(ssh, password, device, log)
                verified = all(ok is not False for _, ok, _ in results)
                if not verified:
                    hint = 'Kopie erstellt, aber Prüfung nicht bestanden: ' + ', '.join(
                        n for n, ok, _ in results if ok is False)
            else:
                hint = ' | '.join(l for l in clone_output[-3:] if l.strip())[:300]

            status = 'success' if (exit_code == 0 and not clone_aborted and verified) else 'error'
            result_msg = ('erfolgreich abgeschlossen und geprüft' if status == 'success'
                          else (f'fehlgeschlagen (Exit {exit_code})' if exit_code != 0
                                else 'erstellt, aber die Prüfung wurde nicht bestanden'))
            log(f"[{_ts()}] Backup {result_msg}")
            if exit_code == 0:
                log_queue.put("[FORTSCHRITT] 100% ▕████████████████████▏ Backup abgeschlossen")

        ssh.close()

    except Exception as e:
        log(f"[FEHLER] {e}")
        hint = str(e)[:300]
    finally:
        stop_monitor.set()
        monitor_thread.join(timeout=5)
        started = active_backups[pi_id]['started_at']
        duration = int((datetime.now() - started).total_seconds())
        conn = get_db()
        conn.execute(
            "UPDATE backups SET status=?, finished_at=?, duration_seconds=? WHERE id=?",
            (status, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), duration, backup_id)
        )
        conn.commit()
        conn.close()
        active_backups[pi_id]['status'] = status
        # Eine einzige Meldung mit Ergebnis und Pruefung (Pushover und Telegram ueber openHAB)
        try:
            _notify(pi, status, duration, results, hint, log)
        except Exception:
            pass
        log_queue.put(None)
        active_backups.pop(pi_id, None)


def run_verify(pi_id: int):
    conn = get_db()
    pi = conn.execute("SELECT * FROM pis WHERE id=?", (pi_id,)).fetchone()
    conn.close()
    if not pi:
        return None

    log_queue = queue.Queue()
    active_verifies[pi_id] = log_queue

    t = threading.Thread(target=_verify_worker, args=(dict(pi), log_queue), daemon=True)
    t.start()
    return log_queue


def _verify_worker(pi, log_queue):
    password = decrypt_password(pi['password'])
    device = pi.get('backup_device') or '/dev/sda'

    def log(msg):
        log_queue.put(msg)

    try:
        ssh = _connect(pi, password)
        log(f"[{_ts()}] Verbunden — starte Verifikation von {device}")
        log("=" * 50)

        log("\n▶ Partitionstabelle")
        out = _exec_out(ssh, password, f"parted {device} print 2>&1")
        log(out)

        log(f"\n▶ Dateisystem-Check Boot-Partition ({_part(device, 1)})")
        out = _exec_out(ssh, password, f"fsck -n {_part(device, 1)} 2>&1 | tail -8")
        log(out)

        log(f"\n▶ Dateisystem-Check Root-Partition ({_part(device, 2)})")
        out = _exec_out(ssh, password, f"fsck -n {_part(device, 2)} 2>&1 | tail -8")
        log(out)

        log("\n▶ Kritische Boot-Dateien")
        script = (
            f"mkdir -p /tmp/_vb && mount {_part(device, 1)} /tmp/_vb 2>/dev/null; "
            "for f in cmdline.txt config.txt kernel8.img; do "
            "  [ -f /tmp/_vb/$f ] && echo \"  ✓ $f\" || echo \"  ✗ $f FEHLT\"; "
            "done; umount /tmp/_vb 2>/dev/null"
        )
        out = _exec_out(ssh, password, script)
        log(out)

        log("\n▶ fstab UUID Abgleich")
        script2 = (
            f"mkdir -p /tmp/_vr && mount {_part(device, 2)} /tmp/_vr 2>/dev/null; "
            "cat /tmp/_vr/etc/fstab 2>/dev/null | grep -v '^#' | grep -v '^$'; "
            "echo '--- Partitions-UUIDs ---'; "
            f"blkid {_part(device, 1)} {_part(device, 2)} 2>/dev/null; "
            "umount /tmp/_vr 2>/dev/null"
        )
        out = _exec_out(ssh, password, script2)
        log(out)

        ssh.close()
        log("\n" + "=" * 50)
        log(f"[{_ts()}] Verifikation abgeschlossen")
        log("Wenn alle Checks ✓ und UUIDs übereinstimmen → Image bootfähig")

    except Exception as e:
        log(f"[FEHLER] {e}")
    finally:
        log_queue.put(None)
        active_verifies.pop(id(log_queue), None)


def open_image_stream(pi_id: int):
    """Opens SSH + dd|gzip stream. Returns (ssh, channel, filename) or raises."""
    conn = get_db()
    pi = conn.execute("SELECT * FROM pis WHERE id=?", (pi_id,)).fetchone()
    conn.close()
    if not pi:
        raise ValueError("Pi nicht gefunden")

    pi = dict(pi)
    password = decrypt_password(pi['password'])
    device = pi.get('backup_device') or '/dev/sda'

    ssh = _connect(pi, password)
    transport = ssh.get_transport()
    chan = transport.open_session()
    cmd = f'echo {_sq(password)} | sudo -S dd if={device} bs=4M 2>/dev/null | gzip -c'
    chan.exec_command(cmd)

    name_safe = (pi['name']
                 .replace(' ', '_').replace('(', '').replace(')', '')
                 .replace(',', '').replace('/', '-').strip('_'))
    filename = f"{name_safe}_{datetime.now().strftime('%Y-%m-%d')}.img.gz"

    return ssh, chan, filename


def get_sizes(pi_id: int):
    conn = get_db()
    pi = conn.execute("SELECT * FROM pis WHERE id=?", (pi_id,)).fetchone()
    conn.close()
    if not pi:
        return None

    try:
        password = decrypt_password(pi['password'])
        ssh = _connect(dict(pi), password)
        device = pi['backup_device'] or '/dev/sda'

        lsblk = _exec_out(ssh, password, "lsblk -o NAME,SIZE,FSUSE%,MOUNTPOINT 2>&1")
        df_main = _exec_out(ssh, password, "df -h / 2>&1")
        df_backup = _exec_out(ssh, password, f"df -h {device} 2>/dev/null || echo 'Backup-SD nicht gemountet'")
        ssh.close()
        return {'lsblk': lsblk, 'df_main': df_main, 'df_backup': df_backup}
    except Exception as e:
        return {'error': str(e)}


def _connect(pi, password):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(pi['ip'], port=pi.get('port', 22), username=pi['user'], password=password, timeout=30)
    ssh.get_transport().set_keepalive(30)
    return ssh


def _exec(ssh, password, cmd, log_fn):
    full = f'echo {_sq(password)} | sudo -S bash -c {_sq(cmd)} 2>&1'
    _, stdout, _ = ssh.exec_command(full)
    for line in stdout:
        log_fn(line.rstrip())


def _exec_out(ssh, password, cmd) -> str:
    full = f'echo {_sq(password)} | sudo -S bash -c {_sq(cmd)} 2>&1'
    _, stdout, _ = ssh.exec_command(full)
    return stdout.read().decode('utf-8', errors='replace').strip()


def _ts():
    return datetime.now().strftime('%H:%M:%S')


def _part(device: str, n: int) -> str:
    """Returns correct partition name: sda->sda1, mmcblk0->mmcblk0p1"""
    if device.rstrip('/').endswith(tuple('0123456789')):
        return f"{device}p{n}"
    return f"{device}{n}"


def _sq(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"
