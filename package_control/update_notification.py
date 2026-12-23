"""
Informs about available package updates via status bar.
"""

import json
import os

import sublime
import sublime_plugin

from . import sys_path
from .console_write import console_write

STATUS_KEY = "_package_control_updates"


class PendingUpdates:
    """
    Persists names of packages with available updates, so they can be reported
    after restarting ST without searching for updates again.

    :param path:
        The file to store names in. Defaults to a file in ST's cache directory.
    """

    def __init__(self, path=None):
        self._path = path

    @property
    def path(self):
        return self._path or os.path.join(sys_path.pc_cache_dir(), "pending_updates.json")

    def _read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fobj:
                names = json.load(fobj)
            if isinstance(names, list):
                return names
        except (OSError, ValueError):
            pass
        return None

    def is_known(self):
        """
        :return:
            ``False``, if no search has stored its result, yet. That's different
            from an empty list, which means no updates have been found.
        """

        return self._read() is not None

    def load(self):
        return {name for name in self._read() or () if isinstance(name, str)}

    def save(self, names):
        try:
            with open(self.path, "w", encoding="utf-8") as fobj:
                json.dump(sorted(names), fobj)
        except OSError as e:
            console_write("Unable to save pending updates - %s", e)

    def reset(self):
        """
        Forget everything, so pending updates are unknown
        """

        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except OSError as e:
            console_write("Unable to reset pending updates - %s", e)


def _all_views():
    return [view for window in sublime.windows() for view in window.views()]


class UpdateStatusBar:
    """
    A permanent status bar message, which is displayed in all views.

    :param views:
        A callable returning all currently open views
    """

    def __init__(self, views=_all_views):
        self.views = views
        self.message = None

    def show(self, message):
        """
        :param message:
            The message to display or ``None`` to remove it
        """

        self.message = message
        for view in self.views():
            if message:
                self.apply(view)
            else:
                view.erase_status(STATUS_KEY)

    def apply(self, view):
        if self.message:
            view.set_status(STATUS_KEY, self.message)


class UpdateNotification:
    """
    Keeps the status bar in sync with the list of pending updates.
    """

    def __init__(self, store=None, status_bar=None):
        self.store = store or PendingUpdates()
        self.status_bar = status_bar or UpdateStatusBar()

    def publish(self, names):
        """
        Replace the list of packages with available updates
        """

        names = set(names)
        self.store.save(names)
        self._show(names)

    def discard(self, names):
        """
        Remove packages, which no longer have an update pending
        """

        pending = self.store.load()
        if pending & set(names):
            self.publish(pending - set(names))

    def restore(self, installed):
        """
        Display updates found by a previous run

        :param installed:
            A set of names of installed packages
        """

        self._show(self.store.load() & set(installed))

    def is_known(self):
        """
        Whether a previous run has searched for updates to display
        """

        return self.store.is_known()

    def clear(self):
        """
        Display nothing and forget pending updates
        """

        self.store.reset()
        self._show(())

    def _show(self, names):
        num = len(names)
        if num:
            plural = "s" if num != 1 else ""
            self.status_bar.show('Package Control: {} package update{} available'.format(num, plural))
        else:
            self.status_bar.show(None)


update_notification = UpdateNotification()
"""The notification shared by all package operations"""


class UpdateStatusListener(sublime_plugin.EventListener):
    """
    Adds the update notification to views, which are opened or focused later
    """

    def on_new_async(self, view):
        update_notification.status_bar.apply(view)

    def on_load_async(self, view):
        update_notification.status_bar.apply(view)

    def on_activated_async(self, view):
        update_notification.status_bar.apply(view)
