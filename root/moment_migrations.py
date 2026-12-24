"""
Data steps for the migrations that turn dates into times (root/moments.py,
plans/stock-count-fixes.md 6.2 and 6.3). Kept apart from moments.py so the
migrations keep working if that module changes.

Every existing value becomes 15:00 Karachi time on its Karachi date, so no
record changes day:

    stored='date'  a column that was a date until the AlterField before this
                   step. PostgreSQL cast it to midnight in the session's
                   timezone; SQLite copied the date text as it was.
    stored='time'  a column that already held a time (date_issued, or a
                   converted column on the way back): its Karachi date.

A column going back to a date (reverse) is first set to 15:00 here, so the
cast to a date in UTC (10:00) gives the same day; on SQLite the text is then
cut to the date (trim_sqlite).
"""
import datetime

from django.conf import settings
from django.utils import timezone

BACKDATED_TIME = datetime.time(15, 0)


def _columns(apps, fields):
    for app_label, model_name, field_name in fields:
        model = apps.get_model(app_label, model_name)
        yield model._meta.db_table, model._meta.get_field(field_name).column


def _day(value, stored):
    """The Karachi date of a value SQLite returned (a string, a date or a
    naive UTC date+time, depending on the declared type)."""
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 10:
            return datetime.date.fromisoformat(text)
        value = datetime.datetime.fromisoformat(text.replace('Z', ''))
    if not isinstance(value, datetime.datetime):
        return value
    if stored == 'date':
        return value.date()
    if timezone.is_naive(value):
        value = value.replace(tzinfo=datetime.timezone.utc)
    return timezone.localtime(value, timezone.get_default_timezone()).date()


def _sqlite(connection, table, column, stored):
    zone = timezone.get_default_timezone()
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT id, "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL')
        rows = cursor.fetchall()
        updates = []
        for pk, value in rows:
            moment = timezone.make_aware(
                datetime.datetime.combine(_day(value, stored), BACKDATED_TIME), zone)
            updates.append((connection.ops.adapt_datetimefield_value(moment), pk))
        if updates:
            cursor.executemany(f'UPDATE "{table}" SET "{column}" = %s WHERE id = %s', updates)


def _postgresql(connection, table, column, stored):
    # A cast date sits at midnight in the session's timezone, so reading it
    # back in that timezone gives the date it was.
    source = "current_setting('TimeZone')" if stored == 'date' else '%s'
    params = [] if stored == 'date' else [settings.TIME_ZONE]
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE "{table}" SET "{column}" = '
            f'(("{column}" AT TIME ZONE {source})::date + TIME \'15:00\') AT TIME ZONE %s '
            f'WHERE "{column}" IS NOT NULL',
            params + [settings.TIME_ZONE])


def backdated(fields, stored):
    """A RunPython step: every value of these (app, model, field) columns at
    15:00 Karachi time on its date."""
    def run(apps, schema_editor):
        connection = schema_editor.connection
        for table, column in _columns(apps, fields):
            if connection.vendor == 'postgresql':
                _postgresql(connection, table, column, stored)
            elif connection.vendor == 'sqlite':
                _sqlite(connection, table, column, stored)
            else:
                raise RuntimeError(f'No time step for {connection.vendor}.')
    return run


def checks_now(apps, schema_editor):
    """A RunPython step: on PostgreSQL, run the foreign-key checks the data
    steps left waiting, now instead of at commit.

    Changing a column's type rewrites every row of its table inside the
    migration's transaction, so each later UPDATE of those rows queues a
    deferred foreign-key check (PostgreSQL always checks rows its own
    transaction wrote). The indexes Django adds when the migration ends, and
    any ALTER TABLE, are refused while checks wait: "cannot CREATE INDEX ...
    because it has pending trigger events" (production, 23 Dec 2026).
    SET CONSTRAINTS ALL IMMEDIATE runs the waiting checks at once; the
    setting ends with the migration's transaction."""
    if schema_editor.connection.vendor != 'postgresql':
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')


def trim_sqlite(fields):
    """A RunPython step for the way back on SQLite: cut the converted text to
    its date (PostgreSQL's cast already does)."""
    def run(apps, schema_editor):
        connection = schema_editor.connection
        if connection.vendor != 'sqlite':
            return
        with connection.cursor() as cursor:
            for table, column in _columns(apps, fields):
                cursor.execute(f'UPDATE "{table}" SET "{column}" = substr("{column}", 1, 10) '
                               f'WHERE "{column}" IS NOT NULL')
    return run
