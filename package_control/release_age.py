import time
from datetime import datetime, timezone

from .console_write import console_write

SETTING = "auto_upgrade_min_age"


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
                """
                Ignoring setting "%s", as %r is not a number of hours
                """,
                (SETTING, value),
            )
            return cls()

    def is_mature(self, release):
        """
        :param release:
            A release dict with a ``date`` key, which is in UTC unless it
            specifies an offset.

        :return:
            ``True``, if the release is old enough. A release of unknown age is
            only accepted, if no minimum age is required.
        """

        if not self.min_age_hours:
            return True

        try:
            date = datetime.fromisoformat(release["date"])
        except (KeyError, TypeError, ValueError):
            return False

        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)

        return self.clock() - date.timestamp() >= self.min_age_hours * 3600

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

        releases = list(filter(self.is_mature, info["releases"]))
        if not releases:
            return None

        return {**info, "releases": releases}
