import sublime
import threading

from . import __version__, library
from .cache import get_cache, set_cache
from .console_write import console_write
from .download_manager import is_download_allowed, update_url
from .downloaders.downloader_exception import NetworkException
from .downloaders.rate_limit_exception import RateLimitException, RateLimitSkipException
from .failures import Failures, failure_message
from .package_version import PackageVersion, version_sort
from .providers import channel_provider_for, fetch_all, repo_provider_for
from .providers.provider_exception import ProviderException
from .providers.release_resolver import is_unresolved, resolve_records
from .selectors import is_compatible_platform, is_compatible_python, is_compatible_version

DEFAULT_CHANNEL = "https://packages.sublimetext.com/channel_v4.json"
DEFAULT_CHANNEL_ST3 = "https://packages.sublimetext.com/channel_v3.json"
OLD_DEFAULT_CHANNELS = {
    "https://packagecontrol.io/channel_v3.json",
    "https://packagecontrol.io/channel.json",
    "https://sublime.wbond.net/channel.json",
    "https://sublime.wbond.net/repositories.json",
}

STATE_IDLE = 0
STATE_FETCHING = 1
STATE_FETCHED = 2
STATE_FAILED = 3


def _is_well_typed(release):
    """
    Badly typed values must be dropped, as they'd abort processing of all sources
    """

    return (
        all(isinstance(release.get(key, ""), str) for key in ("sublime_text", "url", "version"))
        and isinstance(release.get("python_versions", []), (list, str))
    )


def default_channel():
    """
    :return:
        The URL of the default channel to fetch, as ST3 doesn't support the
        scheme of ``DEFAULT_CHANNEL``
    """

    return DEFAULT_CHANNEL_ST3 if int(sublime.version()) < 4000 else DEFAULT_CHANNEL


class PackageRegistry:
    """
    A collection of packages and libraries

    Aggregates packages and libraries from all specified `Provider` instances,
    such as channels and repositories.

    :param settings:
        A dict containing configuration for providers and http clients:
        - `channels`
        - `repositories`

        downloader/provider specific:
        - `debug`
        - `package_name_map`
        - `http_basic_auth`
        - `cache_length`
        - `timeout`
        - `http_proxy`
        - `proxy_username`
        - `proxy_password`
    """

    __slots__ = [
        "default_channel_names",
        "failures",
        "libraries",
        "lock",
        "packages",
        "renamed_packages",
        "repositories",
        "settings",
        "state",
        "unavailable_libraries",
        "unavailable_packages",
    ]

    def __init__(self, settings):
        self.lock = threading.Lock()
        self.state = STATE_IDLE
        self.settings = settings
        self.default_channel_names = set()
        self.failures = Failures()
        self.libraries = {}
        self.packages = {}
        self.renamed_packages = {}
        self.repositories = []
        self.unavailable_libraries = set()
        self.unavailable_packages = set()

    def ensure_fetched(self):
        """
        Check state flag to fetch channels and repositories on demand.

        The method ensures only the first of concurrently scheduled tasks
        (e.g. via asyncio.gather()) actually executes fetch() and the others
        just wait for its completion.
        """
        if self.state != STATE_FETCHED:
            with self.lock:
                if self.state == STATE_IDLE:
                    self.fetch()

    def fetch(self):
        """
        Fetch channels and repositories and set state flag accordingly.
        """
        self.state = STATE_FETCHING
        try:
            self._fetch()
        except BaseException:
            self.state = STATE_FAILED
            raise
        else:
            self.state = STATE_FETCHED

    def _report_failed_sources(self, failed_sources):
        """
        Print the errors of sources, which couldn't be fetched

        Sources are fetched by each ``PackageManager`` again, so each message is
        only printed once per ``cache_length`` period.

        :param failed_sources:
            A dict of URLs and exceptions
        """

        for url, exc in failed_sources.items():
            self._report_once(failure_message(url, exc))

    def _report_unresolvable(self, kind, names, broken_records):
        """
        Print, which packages or libraries are missing, as their releases couldn't
        be looked up

        :param kind:
            "packages" or "libraries"

        :param names:
            The names of the missing ones

        :param broken_records:
            A dict of names and exceptions
        """

        # many may fail for the same reason, e.g. a rate limit
        reasons = {}
        for name in sorted(names):
            reasons.setdefault(str(broken_records[name]), []).append(name)

        for reason, affected in sorted(reasons.items()):
            self._report_once("Unable to get releases of the {} {}: {}".format(kind, ", ".join(affected), reason))

    def _report_once(self, message):
        """
        Print a message only once per ``cache_length`` period, as data is fetched
        by each ``PackageManager`` again

        :param message:
            The unicode string to print
        """

        cache_key = "reported." + message
        if not get_cache(cache_key):
            set_cache(cache_key, True, self.settings.get("cache_length", 300))
            console_write(message)

    def _fetch(self):
        providers = []
        failed_sources = {}

        debug = self.settings.get("debug", False)
        if debug:
            import time

            start_time = time.time()

            console_write(
                """
                Fetching list of available packages and libraries
                  Platform: %s-%s
                  Sublime Text Version: %s
                  Package Control Version: %s
                """,
                (
                    sublime.platform(),
                    sublime.arch(),
                    sublime.version(),
                    __version__,
                ),
            )

        found_default = False
        default_url = default_channel()

        for url in reversed(self.settings.get("channels", [])):
            url = url.strip()
            if url in OLD_DEFAULT_CHANNELS:
                if found_default:
                    continue
                found_default = True
                url = DEFAULT_CHANNEL

            if url.lower() == DEFAULT_CHANNEL:
                url = default_url

            provider = channel_provider_for(update_url(url, False), self.settings)
            if provider:
                providers.append(provider)
            else:
                failed_sources[url] = ProviderException(
                    "{} is not a supported channel.".format(url)
                )

        for url in reversed(self.settings.get("repositories", [])):
            url = url.strip()
            provider = repo_provider_for(update_url(url, False), self.settings)
            if provider:
                providers.append(provider)
            else:
                failed_sources[url] = ProviderException(
                    "{} is not a supported repository.".format(url)
                )

        fetch_all(providers)

        # names, which are publicly known
        default_channel_names = set()
        for provider in providers:
            if provider.url == default_url:
                for name, pkg in provider.packages.items():
                    default_channel_names.add(name)
                    previous_names = pkg.get("previous_names") or []
                    if not isinstance(previous_names, list):
                        previous_names = [previous_names]
                    default_channel_names.update(n for n in previous_names if isinstance(n, str))

        # merge in strict order
        broken_libraries = {}
        broken_packages = {}
        libraries = {}
        packages = {}
        for provider in providers:
            for lib in provider.library_records():
                # Convert legacy dependency names to official pypi package names.
                # This is required for forward compatibility with upcomming changes
                # in scheme 4.0.0. Do it here to apply only on client side.
                name = lib["name"] = library.translate_name(lib["name"])
                dist_name = library.escape_name(name).lower()
                libraries.setdefault(dist_name, []).append(lib)

            for pkg in provider.package_records():
                packages.setdefault(pkg["name"], []).append(pkg)
            if provider.broken_libraries:
                broken_libraries.update(provider.broken_libraries)
            if provider.broken_packages:
                broken_packages.update(provider.broken_packages)
            if provider.failed_sources:
                failed_sources.update(provider.failed_sources)

        # look up releases of the records, which are going to be used
        unresolvable_libraries = self._resolve_releases(libraries, True, broken_libraries)
        unresolvable_packages = self._resolve_releases(packages, False, broken_packages)

        # filter and sort supported libraries
        supported_libraries = {}
        unavailable_libraries = set()
        for name, records in sorted(libraries.items()):
            # the source with the highest priority providing compatible releases wins
            for lib in reversed(records):
                releases = self._compatible_library_releases(lib["name"], lib["releases"])
                if releases:
                    lib["releases"] = releases
                    supported_libraries[name] = lib
                    break
            else:
                # it is unknown, whether unresolvable ones are compatible
                if name not in unresolvable_libraries:
                    unavailable_libraries.add(name)

        # filter and sort supported packages
        supported_packages = {}
        unavailable_packages = set()
        for name, records in sorted(packages.items()):
            for pkg in reversed(records):
                releases = self._compatible_package_releases(name, pkg["releases"])
                if releases:
                    pkg["releases"] = releases
                    supported_packages[name] = pkg
                    break
            else:
                if name not in unresolvable_packages:
                    unavailable_packages.add(name)

        # determine renamed packages
        renamed_packages = {}
        # A failed source may be the one publishing a package of a previous name,
        # so nothing is renamed, unless all names are known.
        if not failed_sources:
            # claims of sources with higher priority overwrite those of lower ones
            for provider in providers:
                for package in sorted(provider.package_records(), key=lambda pkg: pkg["name"]):
                    # ignore records, which are not used
                    if supported_packages.get(package["name"]) is not package:
                        continue

                    previous_names = package.get("previous_names", [])
                    if not isinstance(previous_names, list):
                        previous_names = [previous_names]

                    for previous_name in previous_names:
                        # Ignore names of packages, which are still published by any source,
                        # as otherwise any other package could take over their installations.
                        # Package Control must never be replaced, even if no source lists it.
                        if (
                            previous_name not in packages
                            and previous_name not in broken_packages
                            and previous_name.casefold() != "package control"
                        ):
                            renamed_packages[previous_name] = package["name"]

        # print stats to console
        if debug:
            msg = "Fetched {} packages and {} libraries in {:.3f}s."
            msg = msg.format(len(packages), len(libraries), time.time() - start_time)
            if broken_packages:
                msg += "\n  {} broken packages dropped.".format(len(broken_packages))
                for name, exc in sorted(broken_packages.items()):
                    msg += "\n  - {}: {}".format(name, exc)
            if unavailable_packages:
                msg += "\n  {} incompatible packages dropped.".format(len(unavailable_packages))
                msg += "\n    " + ", ".join(sorted(unavailable_packages))
            if broken_libraries:
                msg += "\n  {} broken libraries dropped.".format(len(broken_libraries))
                for name, exc in sorted(broken_libraries.items()):
                    msg += "\n  - {}: {}".format(name, exc)
            if unavailable_libraries:
                msg += "\n  {} incompatible libraries dropped.".format(len(unavailable_libraries))
                msg += "\n    " + ", ".join(sorted(unavailable_libraries))
            if failed_sources:
                msg += "\n  {} sources failed downloading.".format(len(failed_sources))
                for name, exc in sorted(failed_sources.items()):
                    msg += "\n  - {}: {}".format(name, exc)
            console_write(msg)
        else:
            self._report_failed_sources(failed_sources)
            # those, which no source of lower priority provides either
            self._report_unresolvable("packages", unresolvable_packages - set(supported_packages), broken_packages)
            self._report_unresolvable("libraries", unresolvable_libraries - set(supported_libraries), broken_libraries)

        # Keep reasons of missing information to report them to the user
        failures = Failures(failed_sources)
        for names, supported, broken in (
            (unresolvable_packages, supported_packages, broken_packages),
            (unresolvable_libraries, supported_libraries, broken_libraries),
        ):
            for name in names - set(supported):
                # others are problems of the record, not of retrieving it
                if isinstance(broken[name], (NetworkException, RateLimitException, RateLimitSkipException)):
                    failures[name] = broken[name]

        # providers are in ascending order of priority
        repositories = [url for provider in reversed(providers) for url in provider.get_repositories()]

        # apply results
        self.default_channel_names = default_channel_names
        self.failures = failures
        self.unavailable_libraries = unavailable_libraries
        self.unavailable_packages = unavailable_packages
        self.renamed_packages = renamed_packages
        self.repositories = repositories
        self.libraries = supported_libraries
        self.packages = supported_packages

    def _resolve_releases(self, candidates, is_library, broken_records):
        """
        Look up releases of the records with the highest priority, which don't provide an "url"

        Records, which can't be resolved, are removed from ``candidates``, so they
        don't hide those of lower priority, which are resolved in another round.

        :param candidates:
            A dict of lists of records by name, in ascending order of priority

        :param is_library:
            Whether ``candidates`` are libraries

        :param broken_records:
            A dict to add exceptions of unresolvable records to

        :return:
            A set of names of records, which couldn't be resolved
        """
        failed_names = set()
        while True:
            pending = {}
            for name, records in candidates.items():
                for record in reversed(records):
                    if any(is_unresolved(release, is_library) for release in record["releases"]):
                        pending[name] = record
                        break
                    if is_library:
                        if self._compatible_library_releases(record["name"], record["releases"]):
                            break
                    elif self._compatible_package_releases(name, record["releases"]):
                        break

            if not pending:
                return failed_names

            failed = resolve_records(pending, is_library, self.settings)
            for name, exc in failed.items():
                candidates[name].remove(pending[name])
                broken_records[name] = exc
                failed_names.add(name)

    def get_repositories(self):
        """
        A list of URLs of all repositories.

        :return:
            Those of the "repositories" setting, followed by those of each channel
        """
        self.ensure_fetched()
        return list(self.repositories)

    def get_libraries(self):
        """
        A list of library records provided by this repository.

        :return:
            A sorted list of raw or resolved library records.

            ```py
            {
                'name': name,
                'author': author,
                'description': description,
                'issues': URL,
                'releases': [
                    {
                        'url': url,
                        'date': date,
                        'version': version,
                        'platforms': [platform name, ...],
                        'python_versions': ['3.3', '3.8'],
                        'sublime_text': compatible version,
                        'sha256': hex hash
                    }, ...
                ],
                'source': url,
            }
            ```
        """
        self.ensure_fetched()
        return sorted(self.libraries.values(), key=lambda lib: lib["name"].lower())

    def get_library(self, name):
        """
        The record for specified library provided by this repository.

        :return:
            Raw or resolved library record.

            ```py
            {
                'name': name,
                'author': author,
                'description': description,
                'issues': URL,
                'releases': [
                    {
                        'url': url,
                        'date': date,
                        'version': version,
                        'platforms': [platform name, ...],
                        'python_versions': ['3.3', '3.8'],
                        'sublime_text': compatible version,
                        'sha256': hex hash
                    }, ...
                ],
                'source': url,
            }
            ```
        """
        self.ensure_fetched()
        return self.libraries.get(name)

    def get_library_names(self):
        """
        A set of available library names in the registry
        """
        self.ensure_fetched()
        return set(self.libraries.keys())

    def get_packages(self):
        """
        A list of package records provided by this repository.

        :return:
            A sorted list of raw or resolved package records.

            ```py
            {
                'name': name,
                'author': author,
                'description': description,
                'issues': url,
                'homepage': homepage,
                'readme': url,
                'donate': url,
                'labels': [label, ...],
                'previous_names': [old_name, ...],
                'last_modified': last modified date,
                'releases': [
                    {
                        'url': url,
                        'date': date,
                        'version': version,
                        'platforms': [platform name, ...],
                        'sublime_text': compatible version,
                        'libraries': [library name, ...]
                    }, ...
                ],
                'source': url,
            }
            ```
        """
        self.ensure_fetched()
        return sorted(self.packages.values(), key=lambda pkg: pkg["name"].lower())

    def get_package(self, name):
        """
        The record for specified package provided by this repository.

        If `name` is a previous name of a renamed package, return latest
        available record.

        :return:
            Raw or resolved package record.

            ```py
            {
                'name': name,
                'author': author,
                'description': description,
                'issues': url,
                'homepage': homepage,
                'readme': url,
                'donate': url,
                'labels': [label, ...],
                'previous_names': [old_name, ...],
                'last_modified': last modified date,
                'releases': [
                    {
                        'url': url,
                        'date': date,
                        'version': version,
                        'platforms': [platform name, ...],
                        'sublime_text': compatible version,
                        'libraries': [library name, ...]
                    }, ...
                ],
                'source': url,
            }
            ```
        """
        self.ensure_fetched()
        return self.packages.get(self.renamed_packages.get(name, name))

    def is_public_package(self, name):
        """
        Whether the default channel knows a package of that name

        :return:
            ``False``, if unknown or the default channel is not available
        """
        self.ensure_fetched()
        return name in self.default_channel_names

    def get_package_names(self):
        """
        A set of available package names in the registry
        """
        self.ensure_fetched()
        return set(self.packages.keys())

    def _allow_prereleases(self, name):
        """
        :param name:
            The name of a package or library

        :return:
            ``True``, if ``install_prereleases`` setting permits pre-releases of it
        """

        install_prereleases = self.settings.get("install_prereleases")
        return (
            install_prereleases is True
            or isinstance(install_prereleases, list)
            and name in install_prereleases
        )

    def _compatible_library_releases(self, library_name, releases):
        """
        Determine newest release compatible with the current platform,
        python_version and version of Sublime Text

        Note: Currently, drops raw releases, which do not provide an "url".

        Releases downloaded without encryption are ignored, if they don't provide
        a "sha256" hash to verify the download with, unless they are trusted
        according to ``is_download_allowed()``.

        :param library_name:
            The name of the library

        :param releases:
            A list of release dicts

        :return:
            A list of release dicts sorted by version in decending order, with
            platform specific releases preceding generic ones of the same version
        """
        secure_releases = []
        for release in releases:
            url = release.get("url", "")
            if not release.get("sha256") and not is_download_allowed(url, self.settings):
                self._report_once(
                    'Ignoring a release of library "{}", as "sha256" is required for insecure URL {}'.format(
                        library_name, url
                    )
                )
            else:
                secure_releases.append(release)

        allow_prereleases = self._allow_prereleases(library_name)

        compatible_releases = version_sort(
            (
                release
                for release in secure_releases
                if "url" in release
                and _is_well_typed(release)
                and is_compatible_platform(release["platforms"])
                and is_compatible_python(release["python_versions"])
                and is_compatible_version(release["sublime_text"])
                and (allow_prereleases or PackageVersion(release["version"]).is_final)
            ),
            "platforms",
            reverse=True,
        )
        return compatible_releases

    def _compatible_package_releases(self, package_name, releases):
        """
        Determine newest release compatible with the current platform and
        version of Sublime Text

        Note: Currently, drops raw releases, which do not provide an "url".

        :param package_name:
            The name of the package

        :param releases:
            A list of release dicts

        :return:
            A list of release dicts sorted by version in decending order, with
            platform specific releases preceding generic ones of the same version
        """

        allow_prereleases = self._allow_prereleases(package_name)

        compatible_releases = version_sort(
            (
                release
                for release in releases
                if "url" in release
                and _is_well_typed(release)
                and is_compatible_platform(release["platforms"])
                and is_compatible_version(release["sublime_text"])
                and (allow_prereleases or PackageVersion(release["version"]).is_final)
            ),
            "platforms",
            reverse=True,
        )
        return compatible_releases
