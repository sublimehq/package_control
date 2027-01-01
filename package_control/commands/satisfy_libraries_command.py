import threading

import sublime_plugin

from ..activity_indicator import ActivityIndicator
from ..console_write import console_write
from ..operation_lock import operation_lock
from ..package_manager import PackageManager
from ..show_error import report_result, show_error
from ..update_notification import update_notification


class SatisfyLibrariesCommand(sublime_plugin.ApplicationCommand):

    """
    A command that finds all libraries required by the installed packages
    and makes sure they are all installed and up-to-date.
    """

    def run(self):

        def satisfy():
            manager = PackageManager()

            with ActivityIndicator('Satisfying libraries...') as progress, operation_lock.acquire(progress):
                error = False

                required_libraries = manager.find_required_libraries()

                if not manager.cleanup_libraries(required_libraries=required_libraries):
                    show_error(
                        '''
                        One or more orphaned libraries could not be removed.

                        Please check the console for details.
                        '''
                    )
                    error = True

                if not manager.install_libraries(libraries=required_libraries, fail_early=False):
                    report_result(
                        'One or more libraries could not be installed or updated. '
                        'Please check the console for details.',
                        manager.get_failures(),
                        error=True
                    )
                    error = True

                update_notification.refresh_libraries(manager)

                if not error:
                    message = 'All libraries have been satisfied!'
                    console_write(message)
                    progress.finish(message)

        threading.Thread(target=satisfy).start()
