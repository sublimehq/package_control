import html
import threading
from datetime import datetime

import sublime
import sublime_plugin

from .. import text
from ..activity_indicator import ActivityIndicator
from ..console_write import console_write
from ..package_manager import PackageManager
from ..show_error import show_message
from ..sys_path import python_versions

USE_QUICK_PANEL_ITEM = hasattr(sublime, "QuickPanelItem")


class ListAvailableLibrariesCommand(sublime_plugin.ApplicationCommand):

    """
    A command that presents the list of available packages and allows the
    user to pick one to install.
    """

    def run(self):
        def show_quick_panel():
            manager = PackageManager()

            with ActivityIndicator("Loading libraries...") as progress:
                libraries = manager.registry.get_libraries()
                if not libraries:
                    message = "There are no libraries available for installation"
                    console_write(message)
                    progress.finish(message)
                    show_message(
                        """
                        %s

                        Please see https://packagecontrol.io/docs/troubleshooting for help
                        """,
                        message,
                    )
                    return

            if USE_QUICK_PANEL_ITEM:
                self.show_quick_panel_st4(libraries)
            else:
                self.show_quick_panel_st3(libraries)

        threading.Thread(target=show_quick_panel).start()

    @staticmethod
    def description(info):
        description = info.get("description")
        return description if isinstance(description, str) and description else "No description provided"

    @staticmethod
    def latest_releases(releases):
        versions = []
        for pyver in python_versions():
            for release in releases:
                if pyver in release["python_versions"]:
                    versions.append([release["version"], pyver])
                    break

        if not versions:
            return ""

        if len(versions) > 1 and versions[0][0] != versions[1][0]:
            return ",".join(
                " v{} (py{})".format(ver, pyver)
                for ver, pyver in versions
            )

        return " v" + versions[0][0]

    @staticmethod
    def latest_release_date(releases):
        pyver = python_versions()[-1]
        for release in releases:
            if pyver in release["python_versions"]:
                return release["date"].split(" ", 1)[0]

        return releases[0]["date"].split(" ", 1)[0]

    def show_quick_panel_st3(self, libraries):
        items = []
        for info in libraries:
            versions = self.latest_releases(info["releases"])
            if versions:
                items.append([info["name"] + versions, self.description(info)])

        def on_done(picked):
            if picked > -1:
                sublime.set_clipboard(items[picked][0].split(" ", 1)[0])

        sublime.active_window().show_quick_panel(
            items, on_done, sublime.KEEP_OPEN_ON_FOCUS_LOST
        )

    def show_quick_panel_st4(self, libraries):
        items = []
        for info in libraries:
            versions = self.latest_releases(info["releases"])
            if not versions:
                continue

            display_name = info["name"] + versions

            details = [html.escape(self.description(info))]

            issues_link = text.html_link(info.get("issues"))
            if issues_link:
                details.append("report bug: " + issues_link)

            try:
                date = self.latest_release_date(info["releases"])
                annotation = datetime.strptime(date, "%Y-%m-%d").strftime(
                    "Updated on %a %b %d, %Y"
                )
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                annotation = ""

            items.append(sublime.QuickPanelItem(display_name, details, annotation))

        def on_done(picked):
            if picked > -1:
                sublime.set_clipboard(items[picked].trigger.split(" ", 1)[0])

        sublime.active_window().show_quick_panel(
            items, on_done, sublime.KEEP_OPEN_ON_FOCUS_LOST
        )
