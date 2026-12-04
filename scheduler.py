from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from datetime import datetime
from database import get_db
from ssh_backup import run_backup

scheduler = AsyncIOScheduler()


def init_scheduler():
    scheduler.start()
    _load_jobs()


def _load_jobs():
    scheduler.remove_all_jobs()
    conn = get_db()
    pis = conn.execute(
        "SELECT id, name, schedule_cron, safe_mode FROM pis WHERE schedule_enabled=1"
    ).fetchall()
    conn.close()
    for pi in pis:
        _add_job(pi['id'], pi['name'], pi['schedule_cron'], bool(pi['safe_mode']))


_WEEKDAYS = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')


def _cron_trigger(cron_expr):
    """CronTrigger für eine normale Crontab-Zeile (Wochentag: 0/7 = Sonntag, 1 = Montag).

    APScheduler zählt Wochentage ab Montag = 0. from_crontab() reicht die Zahlen
    unverändert durch, wodurch jeder Lauf einen Tag zu spät startet. Darum werden
    Zahlen hier in Wochentagsnamen übersetzt.
    """
    fields = cron_expr.split()
    if len(fields) != 5:
        raise ValueError(f"Ungültiger Cron-Ausdruck: {cron_expr!r}")
    minute, hour, day, month, weekday = fields
    if weekday != '*' and not any(c.isalpha() for c in weekday):
        days = set()
        for part in weekday.split(','):
            span, _, step = part.partition('/')
            if span == '*':
                first, last = 0, 6
            elif '-' in span:
                first, last = (int(x) for x in span.split('-'))
            else:
                first = int(span)
                last = 7 if step else first
            if not 0 <= first <= last <= 7:
                raise ValueError(f"Ungültiger Wochentag: {part!r}")
            days.update(n % 7 for n in range(first, last + 1, int(step or 1)))
        weekday = ','.join(_WEEKDAYS[n] for n in sorted(days))
    return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=weekday)


def _add_job(pi_id, name, cron_expr, safe_mode):
    try:
        if cron_expr and cron_expr.startswith('once:'):
            dt = datetime.fromisoformat(cron_expr[5:])
            trigger = DateTrigger(run_date=dt)
        else:
            trigger = _cron_trigger(cron_expr)
        scheduler.add_job(
            run_backup,
            trigger,
            id=f'backup_{pi_id}',
            args=[pi_id, safe_mode],
            replace_existing=True,
            name=f'Backup {name}',
        )
    except Exception as e:
        print(f"[Scheduler] Fehler beim Hinzufügen von Job für Pi {pi_id}: {e}")


def update_job(pi_id, name, cron_expr, safe_mode, enabled):
    job_id = f'backup_{pi_id}'
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)
    if enabled:
        _add_job(pi_id, name, cron_expr, safe_mode)


def remove_job(pi_id):
    job_id = f'backup_{pi_id}'
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)


def get_next_run(pi_id) -> str | None:
    job = scheduler.get_job(f'backup_{pi_id}')
    if job and job.next_run_time:
        return job.next_run_time.strftime("%d.%m.%Y %H:%M")
    return None