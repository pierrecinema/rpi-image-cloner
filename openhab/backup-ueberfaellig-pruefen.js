// openHAB-Regel (JS Scripting): "Backup ueberfaellig pruefen"
// Trigger: Cron taeglich, z. B. 0 30 8 * * ?
// Fragt die API des rpi-image-cloner ab und meldet (Pushover + Telegram, eine Meldung) nur bei einem Problem:
//  - letztes erfolgreiches Backup zu alt (woechentlich: > 9 Tage, taeglich: > 2 Tage)
//  - Backup steht seit mehr als 4 Stunden auf "laeuft" (haengt vermutlich)
//  - Cloner nicht erreichbar
// Anpassen: CLONER (Adresse und Port des Cloners) und die Thing-IDs unten.
var CLONER = 'http://192.168.1.201:8099';
var MAX_TAGE_WOECHENTLICH = 9;
var MAX_TAGE_TAEGLICH = 2;
var MAX_LAUFZEIT_STUNDEN = 4;

function holen(pfad) { return JSON.parse(String(actions.HTTP.sendHttpGetRequest(CLONER + pfad, 15000))); }
function zeit(s) { return new Date(String(s).replace(' ', 'T')); }

var probleme = [];
try {
  var pis = holen('/api/pis');
  var jetzt = new Date();
  pis.forEach(function (pi) {
    if (!pi.schedule_enabled) { return; }
    var liste = holen('/api/pis/' + pi.id + '/backups');
    var cron = String(pi.schedule_cron || '').trim().split(/\s+/);
    var taeglich = cron.length >= 5 && cron[2] === '*' && cron[4] === '*';
    var maxTage = taeglich ? MAX_TAGE_TAEGLICH : MAX_TAGE_WOECHENTLICH;
    var letzter = null;
    for (var i = 0; i < liste.length; i++) { if (liste[i].status === 'success' && liste[i].finished_at) { letzter = liste[i]; break; } }
    if (!letzter) {
      probleme.push(pi.name + ': noch nie ein erfolgreiches Backup');
    } else {
      var alter = (jetzt - zeit(letzter.finished_at)) / 86400000;
      if (alter > maxTage) { probleme.push(pi.name + ': letztes erfolgreiches Backup vor ' + Math.floor(alter) + ' Tagen (' + String(letzter.finished_at).substring(0, 16) + '), erlaubt sind ' + maxTage); }
    }
    if (liste.length && liste[0].status === 'running') {
      var std = (jetzt - zeit(liste[0].started_at)) / 3600000;
      if (std > MAX_LAUFZEIT_STUNDEN) { probleme.push(pi.name + ': Backup steht seit ' + Math.floor(std) + ' Stunden auf laeuft (vermutlich haengengeblieben)'); }
    }
  });
} catch (e) {
  probleme.push('Cloner nicht erreichbar (' + CLONER + '): ' + e);
}

if (probleme.length === 0) { console.log('Backup-Ueberwachung: alles in Ordnung'); return; }
var titel = '⚠️ Backup überfällig oder hängt';
var text = probleme.join('\n');
try { var po = actions.get('pushover', 'pushover:pushover-account:XXXXXXXXXX'); if (po) po.sendMessage(text, titel); } catch (e) { console.error('Backup-Ueberwachung Pushover: ' + e); }
try { var tg = actions.get('telegram', 'telegram:telegramBot:telegramBot'); if (tg) tg.sendTelegram(titel + '\n' + text); } catch (e) { console.error('Backup-Ueberwachung Telegram: ' + e); }
console.log('Backup-Ueberwachung gemeldet: ' + text);
