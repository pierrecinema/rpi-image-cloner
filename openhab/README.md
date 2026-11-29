# openHAB-Anbindung (optional)

Diese Dateien gehoeren zu den Benachrichtigungen des rpi-image-cloner (siehe Haupt-README, Abschnitt *Notifications*).

| Datei | Zweck |
|-------|-------|
| `Backup_Meldung.item` | String-Item, an das der Cloner nach jedem Backup eine Meldung schickt |
| `backup-meldung-senden.js` | Regel-Skript (Trigger: Item `Backup_Meldung` received a command): leitet die Meldung an Pushover und Telegram weiter |
| `backup-ueberfaellig-pruefen.js` | Regel-Skript (Trigger: taeglich per Cron): meldet ueberfaellige oder haengende Backups |

Voraussetzungen: openHAB mit JS Scripting, Pushover- und Telegram-Binding. Die Thing-IDs `XXXXXXXXXX` und `telegramBot` in den Skripten durch deine eigenen ersetzen. In openHAB muss der Zugriff auf die REST-API fuer das lokale Netz erlaubt sein (Einstellungen → API-Sicherheit → "Implicit User Role"), sonst traegt man in den Einstellungen des Cloners `notify_openhab_token` ein.
