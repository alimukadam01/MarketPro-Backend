"""
Times on records (plans/stock-count-fixes.md, Phase C).

One clock (6.1): the business timezone, Asia/Karachi (settings.TIME_ZONE),
for the database, the backend and the screens. A date is always the Karachi
date of a time: local_day() here, TruncDate in queries. Never .date() on a
stored time, and never the first 10 characters of a UTC text.

MomentField (6.2) is a date+time column the screens set with a plain date.
Assigning a plain date to one applies the owner's rule (6.3, 22 and 23 Dec):

    a new record dated today ............ the time it is saved (now)
    a new record dated another day ...... 15:00 on that day
    an existing record, date unchanged .. its time stays
    an existing record, date edited ..... the new date, its first time kept

Stock counts differ in one place (owner, 24 Dec 2026): a new count dated
another day gets 9:00 on that day (new_count_moment), so the day's bills,
back-dated to 15:00, come after it and move stock. Counts saved before this
keep the 15:00 the migration gave them.

A date+time is taken as given. Code that makes a new count or history row
for "now" passes new_moment(day) - new_count_moment(day) for a count -
itself, so a recount on the same day is a new moment rather than an edit of
the last one.

The columns stay what they were called. The API shows them as dates, as
before (DayField); date_issued, which always held a time, keeps showing it
(IssuedField). root/apps.py maps the two model fields to them.
"""
import datetime

from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.utils import timezone
from rest_framework import serializers

BACKDATED_TIME = datetime.time(15, 0)
# A back-dated stock count: the morning, before the day's bills (24 Dec).
COUNT_TIME = datetime.time(9, 0)


def is_day(value):
    """A plain date, not a date+time."""
    return isinstance(value, datetime.date) and not isinstance(value, datetime.datetime)


def local_day(value):
    """The Karachi date of a time; a plain date as it is; None as None."""
    if value is None or is_day(value):
        return value
    if timezone.is_naive(value):
        return value.date()
    return timezone.localtime(value).date()


def at(day, time):
    """`day` at `time`, Karachi time."""
    return timezone.make_aware(datetime.datetime.combine(day, time))


def new_moment(day, now=None):
    """The time a new record dated `day` gets: now for today, else 15:00."""
    now = now or timezone.now()
    if day == timezone.localdate(now):
        return now
    return at(day, BACKDATED_TIME)


def new_count_moment(day, now=None):
    """The time a new stock count dated `day` gets: now for today, else 9:00
    (the default location's count and the other locations' alike)."""
    now = now or timezone.now()
    if day == timezone.localdate(now):
        return now
    return at(day, COUNT_TIME)


def moved_moment(day, previous):
    """The time a record that held `previous` gets when dated `day`: its own
    time when the date is unchanged, its first time on a new date, and the
    new-record rule when it had no time."""
    if previous is None or is_day(previous):
        return new_moment(day)
    if local_day(previous) == day:
        return previous
    return at(day, timezone.localtime(previous).time())


def as_moment(value):
    """A time from a date or a time: a plain date gets the new-record rule."""
    return new_moment(value) if is_day(value) else value


class MomentDescriptor(DeferredAttribute):
    """Turns a plain date into a time as it is assigned (the rule above)."""

    def __set__(self, instance, value):
        if is_day(value):
            value = moved_moment(value, instance.__dict__.get(self.field.attname))
        instance.__dict__[self.field.attname] = value


class MomentField(models.DateTimeField):
    """
    A date+time a person sets as a date (see the module docstring).

    Strict: a plain date given to a query (filter(field__gt=day), update(
    field=day)) is refused rather than read as midnight. Compare with a time
    (new_moment, at), or with the date part (field__date__gt=day).
    """

    descriptor_class = MomentDescriptor
    strict = True

    def get_prep_value(self, value):
        if self.strict and is_day(value):
            raise TypeError(
                f'{self.model.__name__}.{self.name} holds a time, not a date: compare '
                f'with a time, or use {self.name}__date.')
        return super().get_prep_value(value)

    def to_python(self, value):
        # A date - or a date's text, as an older backlog line kept a
        # count's previous value - is 15:00 that day, as a back-dated
        # record is.
        if isinstance(value, str) and len(value.strip()) == 10:
            value = datetime.date.fromisoformat(value.strip())
        if is_day(value):
            return at(value, BACKDATED_TIME)
        return super().to_python(value)


class IssuedMomentField(MomentField):
    """An invoice's date_issued: always a time, so queries may still pass a
    date as they did (read as midnight)."""

    strict = False


class DayField(serializers.DateField):
    """A MomentField as the screens see it: its Karachi date. Takes a date,
    or a date+time read as its Karachi date; the model adds the time."""

    def to_representation(self, value):
        if value in (None, ''):
            return None
        return super().to_representation(local_day(value))

    def to_internal_value(self, value):
        if isinstance(value, datetime.datetime):
            return local_day(value)
        if isinstance(value, str) and len(value.strip()) > 10:
            return local_day(serializers.DateTimeField().to_internal_value(value))
        return super().to_internal_value(value)


class IssuedField(serializers.DateTimeField):
    """date_issued as the screens see it: a date+time, as before. What is sent
    is read as its Karachi date, and the model sets the time (6.3), so an
    edit that sends 12:00 or midnight keeps the invoice's own time."""

    def to_internal_value(self, value):
        if is_day(value):
            return value
        if isinstance(value, str) and len(value.strip()) == 10:
            return serializers.DateField().to_internal_value(value)
        return local_day(super().to_internal_value(value))
