// openHAB-Regel (JS Scripting): "Backup-Meldung senden"
// Trigger: Item Backup_Meldung received a command
// Der rpi-image-cloner schickt nach jedem Backup EINE Meldung an das Item (erste Zeile = Titel).
// Diese Regel leitet sie unveraendert an Pushover UND Telegram weiter.
// Anpassen: die Thing-IDs 'pushover:pushover-account:...' und 'telegram:telegramBot:...'.
var msg = String(event.receivedCommand || '').trim();
if (!msg) { return; }
var zeilen = msg.split('\n');
var titel = zeilen[0];
var text = zeilen.slice(1).join('\n') || titel;
try { var po = actions.get('pushover', 'pushover:pushover-account:XXXXXXXXXX'); if (po) po.sendMessage(text, titel); } catch (e) { console.error('Backup-Meldung Pushover: ' + e); }
try { var tg = actions.get('telegram', 'telegram:telegramBot:telegramBot'); if (tg) tg.sendTelegram(titel + '\n' + text); } catch (e) { console.error('Backup-Meldung Telegram: ' + e); }
console.log('Backup-Meldung gesendet: ' + titel);
