import os
import sys

import sublime

# Clear module cache to force reloading all modules of this package.
prefix1 = __spec__.parent + "."  # sub modules of Package Control package
prefix2 = "package_control."  # sub modules of package_control namespace package
for module_name in [
    module_name
    for module_name in sys.modules
    if (module_name.startswith((prefix1, prefix2))) and module_name != __name__
]:
    del sys.modules[module_name]
del prefix1
del prefix2

try:
    import sublime_aio
except ImportError:
    from .package_control.vendor import sublime_aio

    # claim it being the global one to avoid monkey patching each module.
    sys.modules["sublime_aio"] = sublime_aio

from .package_control import text
from .package_control.package_io import (
    get_installed_package_path,
    get_package_dir,
    regular_file_exists,
)

has_packed = os.path.exists(get_installed_package_path("Package Control"))
has_unpacked = regular_file_exists("Package Control", "plugin.py")

# Ensure least required ST and python version
if int(sublime.version()) < 4000 or sys.version_info[:2] not in ((3, 8), (3, 14)):
    message = text.format(
        """
        Package Control

        This package requires at least Sublime Text 4 and python 3.8 or 3.14.

        Please consider updating ST or install Package Control 4.
        """
    )
    sublime.error_message(message)

    def plugin_loaded():
        """
        plugin loaded hook

        Disable Package Control to avoid error message popping up again.
        """
        from .package_control.package_disabler import PackageDisabler

        sublime.set_timeout(
            lambda: PackageDisabler.disable_packages({PackageDisabler.DISABLE: "Package Control"})
        )

# Ensure the user has installed Package Control properly
elif __spec__.parent != "Package Control":
    message = text.format(
        """
        Package Control

        This package appears to be installed incorrectly.

        It should be installed as "Package Control", but seems to be installed
        as "%s".

        To fix the issue, please:

        1. Open the "Preferences" menu
        2. Select "Browse Packages\u2026"
        """,
        __spec__.parent,
        strip=False,
    )

    # If installed unpacked
    if os.path.exists(get_package_dir(__spec__.parent)):
        message += text.format(
            """
            3. Rename the folder "%s" to "Package Control"
            4. Restart Sublime Text
            """,
            __spec__.parent,
        )
    # If installed as a .sublime-package file
    else:
        message += text.format(
            """
            3. Browse up a folder
            4. Browse into the "Installed Packages/" folder
            5. Rename "%s.sublime-package" to "Package Control.sublime-package"
            6. Restart Sublime Text
            """,
            __spec__.parent,
        )
    sublime.error_message(message)

elif has_packed and has_unpacked:
    message = text.format(
        """
        Package Control

        It appears you have Package Control installed as both a
        .sublime-package file and a directory inside of the Packages folder.

        To fix this issue, please:

        1. Open the "Preferences" menu
        2. Select "Browse Packages\u2026"
        3. Delete the folder "Package Control"
        4. Restart Sublime Text
        """
    )
    sublime.error_message(message)

else:
    # Make sure the user's locale can handle non-ASCII. A whole bunch of
    # work was done to try and make Package Control work even if the locale
    # was poorly set, by manually encoding all file paths, but it ended up
    # being a fool's errand since the package loading code built into
    # Sublime Text is not written to work that way, and although packages
    # could be installed, they could not be loaded properly.
    try:
        os.path.exists(get_package_dir("fran\u2013ais"))
    except UnicodeEncodeError as exception:
        message = text.format(
            """
            Package Control

            Your system's locale is set to a value that can not handle
            non-ASCII characters. Package Control can not properly work
            unless this is fixed.

            On Linux, please reference your distribution's docs for
            information on properly setting the LANG and LC_CTYPE
            environmental variables. As a temporary work-around, you can
            launch Sublime Text from the terminal with:

              LANG=en_US.UTF-8 LC_CTYPE=en_US.UTF-8 sublime_text

            Error Details:

              %s
            """,
            exception,
            strip=False,
        )
        sublime.error_message(message)

    # Normal execution will finish setting up the package
    else:
        from .package_control.automatic_upgrader import upgrade_scheduler
        from .package_control.commands import *
        from .package_control.update_notification import UpdateStatusListener  # noqa: F401

        def plugin_loaded():
            """
            Run bootstrapping once plugin is loaded

            Bootstrapping is executed with little delay to work around a ST core bug,
            which causes `sublime.load_resource()` to fail when being called directly
            by `bootstrap()` hook.
            """

            from .package_control.bootstrap import bootstrap

            sublime_aio.run_coroutine(bootstrap())

        def plugin_unloaded():
            """
            Don't leave background tasks behind, if plugin is reloaded
            """

            upgrade_scheduler.stop()
