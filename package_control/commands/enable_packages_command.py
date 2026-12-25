import threading

import sublime
import sublime_plugin

from ..package_disabler import PackageDisabler
from ..package_manager import PackageManager
from ..show_error import show_error


class EnablePackagesCommand(sublime_plugin.ApplicationCommand):

    """
    A command that accepts a list of packages to enable,
    or prompts the user to paste a comma-separated list.

    Example:

    ```py
    sublime.run_command("enable_packages", {"packages": ["Package 1", "Package 2"]})
    ```
    """

    def run(self, packages=None):
        if isinstance(packages, list):
            manager = PackageManager()
            unique_packages = set(filter(lambda p: manager.is_compatible(p), packages))

            def worker():
                PackageDisabler.reenable_packages({PackageDisabler.ENABLE: unique_packages})

                if len(unique_packages) == 1:
                    message = 'Package {} successfully enabled.'.format(next(iter(unique_packages)))
                else:
                    message = '{} packages have been enabled.'.format(len(unique_packages))

                sublime.status_message(message)

            threading.Thread(target=worker).start()
            return

        def on_done(input_text):
            packages = []
            for package in input_text.split(','):
                if package:
                    package = package.strip()
                    if package:
                        packages.append(package)

            if not packages:
                show_error('No package names were entered')
                return

            self.run(packages)

        sublime.active_window().show_input_panel(
            'Packages to enable (comma-separated)',
            '',
            on_done,
            None,
            None
        )
