import calendar
import re
import time
from datetime import datetime

from .console_write import console_write

SETTING = 'auto_upgrade_min_age'

# Note: datetime.fromisoformat() doesn't exist in python 3.3
DATE_PATTERN = re.compile(
    r'^(\d{4})-(\d\d)-(\d\d)'
    r'(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.\d+)?)?)?'
    r'(?:Z|([+-])(\d\d):?(\d\d))?$'
)


def parse_date(date):
    """
    :param date:
        An ISO 8601 date string, which is in UTC unless it specifies an offset

    :raises:
        TypeError or ValueError, if the date can't be read

    :return:
        The unix timestamp
    """

    match = DATE_PATTERN.match(date)
    if not match:
        raise ValueError('Unknown date format: {!r}'.format(date))

    parts = match.groups()
    timestamp = calendar.timegm(datetime(*(int(part or 0) for part in parts[:6])).timetuple())

    sign, hours, minutes = parts[6:]
    if sign:
        offset = int(hours) * 3600 + int(minutes) * 60
        timestamp -= offset if sign == '+' else -offset

    return timestamp


class ReleaseAgePolicy:
    """
    Decides whether a release has been public long enough to be used as update.

    :param min_age_hours:
        The minimum age of a release in hours. ``0`` accepts any release.

    :param clock:
        A callable returning the current unix timestamp.
    """

    def __init__(self, min_age_hours=0, clock=time.time):
        self.min_age_hours = max(0, min_age_hours)
        self.clock = clock

    @classmethod
    def from_settings(cls, settings):
        value = settings.get(SETTING, 0)
        try:
            return cls(int(value))
        except (TypeError, ValueError):
            console_write(
                '''
                Ignoring setting "%s", as %r is not a number of hours
                ''',
                (SETTING, value)
            )
            return cls()

    def is_mature(self, release):
        """
        :param release:
            A release dict with a ``date`` key

        :return:
            ``True``, if the release is old enough. A release of unknown age is
            only accepted, if no minimum age is required.
        """

        if not self.min_age_hours:
            return True

        try:
            timestamp = parse_date(release['date'])
        except (KeyError, TypeError, ValueError):
            return False

        return self.clock() - timestamp >= self.min_age_hours * 3600

    def newest_mature(self, releases):
        """
        :param releases:
            A list of release dicts sorted by version in descending order

        :return:
            The first release which is old enough or ``None``
        """

        return next(filter(self.is_mature, releases), None)

    def restrict(self, info):
        """
        :param info:
            A package or library record

        :return:
            A record providing old enough releases only or ``None``, if there
            is no such release. The given record is not modified.
        """

        if not self.min_age_hours:
            return info

        releases = list(filter(self.is_mature, info['releases']))
        if not releases:
            return None

        restricted = dict(info)
        restricted['releases'] = releases
        return restricted
