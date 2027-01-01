import html
import re
from textwrap import dedent

REDACTED = '[redacted]'


def redact_urls(string):
    """
    Removes credentials from URLs

    :param string:
        The text, which may contain URLs

    :return:
        The text without credentials
    """

    return re.sub(r'://[^/?#\s]*@', '://{}@'.format(REDACTED), string)


def redact(string, settings=None):
    """
    Removes credentials from debug output

    :param string:
        The string to be written to the console

    :param settings:
        A dict of the various Package Control settings, whose passwords are
        removed, no matter where they appear.

    :return:
        The string without credentials
    """

    if not isinstance(string, str):
        return string

    # values of HTTP headers, but keep the authentication scheme
    string = re.sub(
        r'(?i)((?:proxy-)?authorization[ \t]*:(?:[ \t]*(?:basic|bearer|digest|negotiate|ntlm|token))?)[ \t]*[^\r\n]+',
        r'\1 ' + REDACTED,
        string
    )
    string = redact_urls(string)

    if settings:
        passwords = [settings.get('proxy_password')]
        # proxies may be specified without scheme, which `redact_urls()` misses
        for key in ('http_proxy', 'https_proxy'):
            proxy = settings.get(key)
            if isinstance(proxy, str):
                userinfo = proxy.split('://', 1)[-1].split('/', 1)[0].rpartition('@')[0]
                passwords.append(userinfo.partition(':')[2])
        basic_auth = settings.get('http_basic_auth')
        if isinstance(basic_auth, dict):
            passwords.extend(
                value[1] for value in basic_auth.values()
                if isinstance(value, (list, tuple)) and len(value) == 2
            )
        for password in passwords:
            if password and isinstance(password, str):
                string = string.replace(password, REDACTED)

    return string


def format(string, params=None, strip=True, indent=None):
    """
    Takes a multi-line string and does the following:

     - dedents
     - removes a single leading newline if the second character is not a newline also
     - converts newlines with text before and after into a single line
     - removes a single trailing newline if the second-to-laster character is not a newline also

    :param string:
        The string to format

    :param params:
        Params to interpolate into the string

    :param strip:
        If the last newline in the string should be removed

    :param indent:
        If all lines should be indented by a set indent after being dedented

    :return:
        The formatted string
    """

    output = string
    if not output:
        return ''

    # Only dedent if not a single-line string. This allows for
    # single-line-formatted string to be printed that include intentional
    # whitespace.
    if output.find('\n') != -1:
        output = dedent(output)

    # If the string starts with just a newline, we want to trim it because
    # it is a side-effect of the code formatting, but if there are two newlines
    # then that means we intended there to be newlines at the beginning
    if output[0] == '\n' and output[1] != '\n':
        output = output[1:]

    # Unwrap lines, taking into account bulleted lists, ordered lists and
    # underlines consisting of = signs
    if output.find('\n') != -1:
        output = re.sub(r'(?<=\S)\n(?=[^ \n\t\d\*\-=])', ' ', output)

    # By default we want to trim a single trailing newline from a string since
    # that is likely from the code formatting, but that trimming is prevented
    # if strip == False, or if there are two trailing newlines, which means we
    # actually wanted whitespace at the end
    if output[-1] == '\n' and strip and output[-2] != '\n':
        output = output[0:-1]

    if params is not None:
        output = output % params

    if indent is not None:
        output = indent + output.replace('\n', '\n' + indent)

    return output


def html_link(url):
    """
    Creates a link to be displayed in quick panels

    Only web links are allowed, as URLs are provided by 3rd parties and ST also
    accepts e.g. ``subl:`` links, which run arbitrary commands.

    :param url:
        The URL to link to

    :return:
        A minihtml link or an empty string, if ``url`` is not a web URL.
    """

    if not isinstance(url, str) or not re.match(r'https?://', url, re.I):
        return ''

    url = html.escape(url)
    return '<a href="{}">{}</a>'.format(url, re.sub(r'^https?://', '', url, flags=re.I))
