import threading

import sublime
import sublime_plugin

from ..activity_indicator import ActivityIndicator
from ..package_tasks import PackageTaskRunner


class InstallPackageCommand(sublime_plugin.ApplicationCommand):

    """
    A command that presents the list of available packages and allows the
    user to pick one to install.
    """

    def run(self):

        def show_quick_panel():
            # the panel lists the latest releases and marks recent ones
            installer = PackageTaskRunner(skip_min_age=True)

            with ActivityIndicator('Loading packages...') as progress:
                tasks = installer.create_package_tasks(actions=(installer.INSTALL, installer.OVERWRITE))
                if not tasks:
                    installer.report_unavailable('installation', progress)
                    return

            def on_done(picked):
                if picked == -1:
                    return

                def worker(task):
                    with ActivityIndicator('Installing package {}'.format(task.package_name)) as progress:
                        installer.run_install_tasks([task], progress)

                threading.Thread(target=worker, args=[tasks[picked]]).start()

            sublime.active_window().show_quick_panel(
                installer.render_quick_panel_items(tasks),
                on_done,
                sublime.KEEP_OPEN_ON_FOCUS_LOST
            )

        threading.Thread(target=show_quick_panel).start()
