import functools

import sublime

from . import text
from .console_write import console_write

TROUBLESHOOTING = 'Please see https://packagecontrol.io/docs/troubleshooting for help'


def report_result(message, failures=None, progress=None, dialog=True, error=False, troubleshooting=False):
    """
    Reports the final result of an operation to console, status bar and dialog

    :param message:
        The single line, which describes the result

    :param failures:
        A ``Failures`` object with errors, which affected the result. They are
        stated in an error dialog.

    :param progress:
        An ``ActivityIndicator`` object to display the final status with

    :param dialog:
        ``False`` to not show a dialog, e.g. if running unattended

    :param error:
        ``True`` to show an error dialog, even without ``failures``

    :param troubleshooting:
        ``True`` to point to the troubleshooting docs, even without ``failures``
    """

    status = '{} ({})'.format(message, failures.summary()) if failures else message
    console_write(status)
    if progress:
        progress.finish(status)
    if not dialog:
        return

    paragraphs = [message]
    if failures:
        paragraphs.append(failures.describe())
    if failures or troubleshooting:
        paragraphs.append(TROUBLESHOOTING)

    show = show_error if error or failures else show_message
    show('%s', '\n\n'.join(paragraphs))


def show_error(string, params=None, strip=True, indent=None):
    """
    Displays an error message with a standard "Package Control" header after
    running the string through text.format()

    :param string:
        The error to display

    :param params:
        Params to interpolate into the string

    :param strip:
        If the last newline in the string should be removed

    :param indent:
        If all lines should be indented by a set indent after being de-dented
    """

    string = text.redact_urls(text.format(string, params, strip=strip, indent=indent))
    if string:
        sublime.set_timeout(functools.partial(sublime.error_message, 'Package Control\n\n' + string), 50)


def show_message(string, params=None, strip=True, indent=None):
    """
    Displays an info message with a standard "Package Control" header after
    running the string through text.format()

    :param string:
        The error to display

    :param params:
        Params to interpolate into the string

    :param strip:
        If the last newline in the string should be removed

    :param indent:
        If all lines should be indented by a set indent after being de-dented
    """

    string = text.redact_urls(text.format(string, params, strip=strip, indent=indent))
    if string:
        sublime.set_timeout(functools.partial(sublime.message_dialog, 'Package Control\n\n' + string), 50)
