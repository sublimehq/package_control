"""
Informs about available package and library updates via status bar.
"""

import json
import os
from threading import RLock

import sublime
import sublime_plugin

from . import library, sys_path
from .console_write import console_write
from .selectors import ST_VERSION

STATUS_KEY = "_package_control_updates"


class PendingUpdates:
    """
    Persists names of packages and libraries with available updates, so they can be reported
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
                data = json.load(fobj)
            # a list of package names is stored by former versions
            if isinstance(data, list):
                return {"packages": data}
            if isinstance(data, dict) and isinstance(data.get("packages"), list):
                return data
        except (OSError, ValueError):
            pass
        return None

    def _load(self, key):
        names = (self._read() or {}).get(key)
        if not isinstance(names, list):
            return set()
        return {name for name in names if isinstance(name, str)}

    def is_known(self):
        """
        :return:
            ``False``, if no search has stored its result, yet. That's different
            from an empty list, which means no updates have been found.
        """

        return self._read() is not None

    def load(self):
        """
        :return:
            A set of names of packages
        """

        return self._load("packages")

    def load_libraries(self):
        """
        :return:
            A set of names of libraries
        """

        return self._load("libraries")

    def save(self, names, libraries=()):
        try:
            with open(self.path, "w", encoding="utf-8") as fobj:
                json.dump({"packages": sorted(names), "libraries": sorted(libraries)}, fobj)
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
    views = []
    for window in sublime.windows():
        if ST_VERSION >= 4081:
            views.extend(window.views(include_transient=True))
        else:
            # Transient views are not listed. If they are not active,
            # they are updated by `UpdateStatusListener` later.
            views.extend(window.views())
            view = window.active_view()
            if view:
                views.append(view)
    return views


class UpdateStatusBar:
    """
    A permanent status bar message, which is displayed in all views.

    :param views:
        A callable returning all currently open views
    """

    def __init__(self, views=_all_views):
        self.views = views
        self.message = None
        # views are activated in another thread than packages are upgraded
        self._lock = RLock()

    def show(self, message):
        """
        :param message:
            The message to display or ``None`` to remove it
        """

        with self._lock:
            self.message = message
            for view in self.views():
                self.apply(view)

    def apply(self, view):
        """
        Display current message in a single view or remove an outdated one
        """

        with self._lock:
            if self.message:
                view.set_status(STATUS_KEY, self.message)
            else:
                view.erase_status(STATUS_KEY)


class UpdateNotification:
    """
    Keeps the status bar in sync with the list of pending updates.
    """

    def __init__(self, store=None, status_bar=None):
        self.store = store or PendingUpdates()
        self.status_bar = status_bar or UpdateStatusBar()
        self.lock = RLock()
        """Protects pending updates, as commands and automatic upgrades run in different threads"""
        # Displayed packages and libraries or ``None``, if nothing was published or
        # restored, yet. The store can't be relied on, as ST's cache may be cleared
        # at any time.
        self._names = None
        self._libraries = None
        self.discarded = set()
        """Names of discarded packages, which may be cleared to track an operation"""

    @property
    def pending(self):
        """
        A set of names of packages with available updates
        """

        with self.lock:
            return self.store.load() if self._names is None else set(self._names)

    @property
    def pending_libraries(self):
        """
        A set of names of libraries with available updates
        """

        with self.lock:
            return self.store.load_libraries() if self._libraries is None else set(self._libraries)

    def publish(self, names, libraries=()):
        """
        Replace the lists of packages and libraries with available updates
        """

        with self.lock:
            self._names = set(names)
            self._libraries = set(libraries)
            self.store.save(self._names, self._libraries)
            self._show()

    def discard(self, names):
        """
        Remove packages, which no longer have an update pending

        Doesn't display remaining ones, unless they have been published or restored.
        """

        names = set(names)
        with self.lock:
            self.discarded |= names

            pending = self.pending
            if pending & names:
                pending -= names
                self.store.save(pending, self.pending_libraries)
                if self._names is not None:
                    self._names = pending
                    self._show()

    def refresh_libraries(self, manager):
        """
        Remove libraries, which no longer have an update pending, e.g. after
        having installed or removed some.

        :param manager:
            The ``PackageManager`` to search updates with
        """

        with self.lock:
            pending = self.pending_libraries
            if not pending:
                return

            remaining = pending & {lib.name for lib in manager.find_library_updates()}
            if remaining != pending:
                self.store.save(self.pending, remaining)
                if self._libraries is not None:
                    self._libraries = remaining
                    self._show()

    def restore(self, installed, installed_libraries=()):
        """
        Display updates found by a previous run

        :param installed:
            A set of names of installed packages

        :param installed_libraries:
            A set of names of installed libraries
        """

        installed_libraries = {library.normalize_name(name) for name in installed_libraries}
        with self.lock:
            self._names = self.store.load() & set(installed)
            self._libraries = {
                name
                for name in self.store.load_libraries()
                if library.normalize_name(name) in installed_libraries
            }
            self._show()

    def is_known(self):
        """
        Whether a previous run has searched for updates to display
        """

        return self.store.is_known()

    def clear(self):
        """
        Display nothing and forget pending updates
        """

        with self.lock:
            self.store.reset()
            self._names = set()
            self._libraries = set()
            self._show()

    def _show(self):
        updates = []
        for kind, names in (("package", self._names), ("library", self._libraries)):
            # libraries are unknown, if only packages have been discarded
            num = len(names or ())
            if num:
                plural = "s" if num != 1 else ""
                updates.append("{} {} update{}".format(num, kind, plural))

        self.status_bar.show(", ".join(updates) + " available" if updates else None)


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
