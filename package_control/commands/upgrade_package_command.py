import threading

import sublime
import sublime_plugin

from ..activity_indicator import ActivityIndicator
from ..package_tasks import USE_QUICK_PANEL_ITEM, PackageTaskRunner


class UpgradePackageCommand(sublime_plugin.ApplicationCommand):

    """
    A command that presents the list of installed packages that can be upgraded
    """

    def run(self):

        def show_quick_panel():
            # the panel lists the latest releases and marks recent ones
            upgrader = PackageTaskRunner(skip_min_age=True)

            with ActivityIndicator('Searching updates...') as progress:
                # packages are not found, while being upgraded by another operation
                with upgrader.operation_lock.acquire(progress):
                    tasks = upgrader.find_updates()
                if tasks is False:
                    upgrader.report_unavailable('upgrade', progress)
                    return

                if not tasks:
                    # libraries are to be updated, even if no package is
                    library_message = upgrader.upgrade_libraries(progress)
                    upgrader.report_up_to_date('All packages up-to-date!', library_message, progress)
                    return

            def on_done(picked):
                if picked == -1:
                    return

                def worker():
                    with ActivityIndicator('Preparing...') as progress:
                        if picked > 0:
                            upgrader.run_upgrade_tasks([tasks[picked - 1]], progress)
                        else:
                            # upgrading all packages doesn't install recent releases
                            PackageTaskRunner(upgrader.manager).upgrade_packages(progress=progress)

                threading.Thread(target=worker).start()

            items = upgrader.render_quick_panel_items(tasks)
            description = "Use this command to install all available upgrades."
            if any(map(upgrader.is_recent, tasks)):
                description = "Install all available upgrades, except recent releases."

            if USE_QUICK_PANEL_ITEM:
                items.insert(0, sublime.QuickPanelItem(
                    "Upgrade All Packages",
                    description
                ))
            else:
                items.insert(0, [
                    "Upgrade All Packages",
                    description,
                    ""
                ])

            sublime.active_window().show_quick_panel(
                items,
                on_done,
                sublime.KEEP_OPEN_ON_FOCUS_LOST
            )

        threading.Thread(target=show_quick_panel).start()
