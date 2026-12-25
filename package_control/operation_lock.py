"""
Prevents package operations from running concurrently.

Commands, start-up clean-up and automatic upgrades run in threads of their own.
If they modified packages at the same time, they'd overwrite each other's files,
re-enable packages, which are still being processed, or remove libraries, which
have just been installed for another package.
"""

import functools
import inspect
import threading
from contextlib import contextmanager

import sublime

from .console_write import console_write


def _report(message):
    console_write(message)
    sublime.status_message('Package Control: ' + message)


class OperationLock:

    """
    A re-entrant lock to be held by a thread, while it modifies packages or libraries.

    Python drops all modules, if this plugin is reloaded, hence each plugin
    instance has a lock of its own. ``close()`` prevents threads, which wait for
    the lock of an unloaded instance, from interfering with the new one.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._owner = None
        self._depth = 0
        self._closed = False

    @contextmanager
    def acquire(self, progress=None):
        """
        Hold the lock, after waiting for operations of other threads to finish.

        Must not be called by ST's main thread. It would cause a deadlock, as the
        active operation modifies settings, which requires the main thread to respond.

        :param progress:
            A running ``ActivityIndicator`` object. It is paused while waiting, as
            the status bar is used by the active operation.

        :raises:
            SystemExit, if lock was closed. It silently ends the calling thread.
        """

        if not self._take(wait=False):
            if not self._closed:
                _report('Waiting for another package operation to finish...')
                if progress:
                    progress.stop()

            if not self._take(wait=True):
                _report('Cancelled pending package operation, because Package Control was unloaded')
                # Note: `threading` prints a traceback for sub-classes
                raise SystemExit

            if progress:
                progress.start()

        try:
            yield
        finally:
            self._release()

    def close(self):
        """
        Cancel all waiting and future operations. The active one is not interrupted,
        as upgrading Package Control itself unloads the plugin.
        """

        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def _take(self, wait):
        """
        :return:
            ``False``, if another thread owns the lock or it was closed.
        """

        thread = threading.get_ident()
        with self._condition:
            if wait:
                self._condition.wait_for(lambda: self._closed or self._owner is None)

            if self._owner != thread:
                if self._closed or self._owner is not None:
                    return False
                self._owner = thread

            self._depth += 1
            return True

    def _release(self):
        with self._condition:
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._condition.notify()


operation_lock = OperationLock()
"""The lock shared by all package operations of this plugin instance"""


def exclusive(method):
    """
    Decorate a method to hold the ``operation_lock`` of its object while running.

    If it is called with a ``progress`` argument, it is paused while waiting.
    """

    signature = inspect.signature(method)

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        progress = signature.bind(self, *args, **kwargs).arguments.get('progress')
        with self.operation_lock.acquire(progress):
            return method(self, *args, **kwargs)

    return wrapper
