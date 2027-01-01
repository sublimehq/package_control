"""
Collects the reasons, why information or files are not available, to report them
"""

from .downloaders.downloader_exception import NetworkException
from .downloaders.rate_limit_exception import RateLimitException, RateLimitSkipException

# dialogs must not grow beyond the screen, if lots of sources fail
MAX_LISTED_FAILURES = 5


def failure_message(source, exception):
    """
    :param source:
        The URL or name of what couldn't be retrieved

    :param exception:
        The error, which occurred

    :return:
        A message, which tells what failed and why
    """

    message = str(exception).strip()
    # rate limits affect many URLs, one message per domain is enough
    if isinstance(exception, (RateLimitException, RateLimitSkipException)) or str(source) in message:
        return message
    return '{}: {}'.format(source, message)


class Failures(dict):

    """
    A dict of URLs or names and the exceptions, which occurred retrieving them
    """

    def merged(self, other):
        """
        :return:
            A new instance containing the failures of both
        """

        result = Failures(self)
        result.update(other)
        return result

    @property
    def is_network_failure(self):
        """
        Whether any server couldn't be reached
        """

        return any(isinstance(exception, NetworkException) for exception in self.values())

    def summary(self):
        """
        :return:
            A few words to append to a status message
        """

        if self.is_network_failure:
            return 'network connection failed'
        return 'some downloads failed, see console'

    def describe(self):
        """
        :return:
            A text to display in a dialog, which states the reasons
        """

        if self.is_network_failure:
            headline = 'Network connection failed. Please check your internet connection and proxy settings.'
        else:
            headline = 'Some information could not be downloaded.'

        # list unreachable servers first, as they are the most likely cause
        ordered = sorted(
            self.items(),
            key=lambda item: (not isinstance(item[1], NetworkException), str(item[0]))
        )
        messages = []
        for source, exception in ordered:
            message = failure_message(source, exception)
            if message not in messages:
                messages.append(message)

        hidden = len(messages) - MAX_LISTED_FAILURES
        if hidden > 0:
            messages[MAX_LISTED_FAILURES:] = ['{} more, see console'.format(hidden)]

        return '{}\n\n{}'.format(headline, '\n'.join('- ' + message for message in messages))
