import json
from urllib.parse import unquote, urlparse

from ..download_manager import http_get, is_local_url, resolve_url, update_url
from ..package_io import is_valid_file_name
from .base_provider import BaseProvider
from .provider_exception import (
    InvalidPackageNameException,
    InvalidRepoFileException,
    ProviderException,
)
from .schema_version import SchemaVersion

library_template = {
    "name": None,
    "description": None,
    "author": None,
    "issues": None,
    "homepage": None,
    "releases": [],
    "source": None,
}

package_template = {
    "details": None,
    "name": None,
    "description": None,
    "author": None,
    "issues": None,
    "homepage": None,
    "readme": None,
    "donate": None,
    "labels": [],
    "releases": [],
    "previous_names": [],
    "last_modified": None,
    "source": None,
}

allowed_raw_release_keys = {
    "asset",
    "base",
    "branch",
    "libraries",
    "platforms",
    "python_versions",
    "sublime_text",
    "tags",
}

allowed_url_release_keys = {
    "date",
    "libraries",
    "platforms",
    "python_versions",
    "sha256",
    "sublime_text",
    "url",
    "version",
}


def normalize(dic, template):
    # treat explicit `null` values like missing ones
    return {key: value if dic.get(key) is None else dic[key] for key, value in template.items()}


def migrate_authors(record):
    """
    Inplace rename "authors" to "author"

    packagecontrol.io provides "authors" in cached records of its channel.
    """
    if "authors" in record:
        record["author"] = record.pop("authors")


def keep_only(dic, allowed_keys):
    for k in tuple(dic.keys()):
        if k not in allowed_keys:
            del dic[k]
    return dic


def is_valid_release(release):
    """
    Check types of release keys, which are evaluated to select releases
    """
    return (
        isinstance(release["sublime_text"], str)
        and isinstance(release["platforms"], list)
        and all(isinstance(platform, str) for platform in release["platforms"])
        and isinstance(release.get("python_versions", []), (list, str))
        and isinstance(release.get("url", ""), str)
        and isinstance(release.get("version", ""), str)
    )


def latest_release_date(releases):
    # releases are not necessarily sorted by date
    dates = [release["date"] for release in releases if isinstance(release.get("date"), str)]
    return max(dates) if dates else None


class RepositoryProvider(BaseProvider):
    """
    Generic repository downloader that fetches package info

    With the current channel/repository architecture where the channel file
    caches info from all includes repositories, these package providers just
    serve the purpose of downloading packages not in the default channel.

    The structure of the JSON a repository should contain is located in
    example-packages.json.

    :param url:
        The URL of the package repository

    :param settings:
        A dict containing configuration for providers and http clients:
        - `debug`
        - `http_basic_auth`
        - `cache_length`
        - `timeout`
        - `http_proxy`
        - `proxy_username`
        - `proxy_password`
    """

    __slots__ = ["included_urls"]

    def __init__(self, url, settings):
        super().__init__(url, settings)
        self.included_urls = set()

    def _is_forbidden_url(self, url):
        """
        Only local sources may refer to local files, as remote ones could otherwise
        make use of any file of the user, or on Windows of network shares.

        :param url:
            A URL found in the file of this provider

        :return:
            ``True``, if the URL must not be used
        """

        return is_local_url(url) and not is_local_url(self.url)

    def get_renamed_packages(self):
        """:return: A dict of the packages that have been renamed"""

        self.ensure_fetched()

        output = {}
        for package in self.packages.values():
            if "previous_names" not in package:
                continue

            previous_names = package["previous_names"]
            if not isinstance(previous_names, list):
                previous_names = [previous_names]

            for previous_name in previous_names:
                output[previous_name] = package["name"]

        return output

    def _fetch(self):
        """
        Fetches the contents of a URL of file path

        :raises:
            ProviderException: when an error occurs trying to open a file
            DownloaderException: when an error occurs trying to open a URL
        """

        # Prevent circular includes
        if self.url in self.included_urls:
            raise ProviderException('Error, repository "{}" already included.'.format(self.url))

        self.included_urls.add(self.url)

        json_string = http_get(self.url, self.settings, "Error downloading repository.")

        try:
            self._parse(json.loads(json_string.decode("utf-8")))
        except InvalidRepoFileException:
            raise
        except Exception as exc:
            raise InvalidRepoFileException(self, "parsing JSON failed! {}".format(exc)) from None

    def _parse(self, content):
        try:
            schema_version = content["schema_version"] = SchemaVersion(content["schema_version"])
        except KeyError:
            raise InvalidRepoFileException(
                self, 'the "schema_version" JSON key is missing.'
            ) from None

        # Main keys depending on scheme version
        if schema_version.major < 4:
            repo_keys = {"packages", "dependencies", "includes"}
        else:
            repo_keys = {"packages", "libraries", "includes"}

        # Check existence of at least one required main key
        if not set(content.keys()) & repo_keys:
            raise InvalidRepoFileException(self, "it doesn't look like a repository.")

        # Check type of existing main keys
        for key in repo_keys:
            if key not in content:
                content[key] = []
            elif not isinstance(content[key], list):
                raise InvalidRepoFileException(self, 'the "{}" key is not an array.'.format(key))

        # Allow repositories to include other repositories, recursively
        repo_providers = []
        for include_url in reversed(content["includes"]):
            if not isinstance(include_url, str):
                self.failed_sources[str(include_url)] = ProviderException(
                    '{!r} in "includes" of {} is not a URL.'.format(include_url, self.url)
                )
                continue

            if self._is_forbidden_url(include_url):
                self.failed_sources[include_url] = ProviderException(
                    "{} is a local file referenced by a remote repository.".format(include_url)
                )
                continue

            try:
                url = update_url(resolve_url(self.url, include_url), False)
            except Exception as exc:
                self.failed_sources[include_url] = exc
                continue
            repo_provider = RepositoryProvider(url, self.settings)
            if repo_provider:
                repo_provider.included_urls = self.included_urls
                repo_providers.append(repo_provider)
            else:
                self.failed_sources[include_url] = ProviderException(
                    "{} is not a supported repository.".format(include_url)
                )

        # todo: run in parallel
        for repo_provider in repo_providers:
            repo_provider.fetch()

        # merge in strict order
        for repo_provider in repo_providers:
            self.update(repo_provider)

        # add inline packages and libaries
        if schema_version.major < 3:
            libs = []
            pkgs = content.get("packages", [])
            migrate_lib = self._normalize_library
            migrate_pkg = self._migrate_package_from_v2
        elif schema_version.major < 4:
            libs = content.get("dependencies", [])
            pkgs = content.get("packages", [])
            migrate_lib = self._migrate_library_from_v3
            migrate_pkg = self._migrate_package_from_v3
        else:
            libs = content.get("libraries", [])
            pkgs = content.get("packages", [])
            migrate_lib = self._normalize_library
            migrate_pkg = self._normalize_package

        for lib in self._migrate_records(libs, migrate_lib, self.broken_libraries):
            lib["source"] = self.url
            self.add_library(lib)

        name_map = self.settings.get("package_name_map", {})
        for pkg in self._migrate_records(pkgs, migrate_pkg, self.broken_packages):
            pkg["name"] = name_map.get(pkg["name"], pkg["name"])
            pkg["source"] = self.url
            pkg["homepage"] = pkg["homepage"] or resolve_url(self.url, pkg["details"]) or self.url
            self.add_package(pkg)

    def _migrate_records(self, records, migrate, broken_records):
        """
        Migrate package or library records one by one, so an invalid one
        doesn't affect the others.

        :param records:
            A list of records as found in the repository or channel.

        :param migrate:
            A function returning the migrated record or ``None``.

        :param broken_records:
            A dict to add invalid records to.

        :returns:
            A generator of migrated records.
        """
        if not isinstance(records, list):
            id = "unknown-{}".format(len(broken_records))
            broken_records[id] = ProviderException("Records are not a list!")
            return

        for record in records:
            try:
                migrated = migrate(record)
            except Exception as exc:
                name = record.get("name") if isinstance(record, dict) else None
                if not isinstance(name, str):
                    name = "unknown-{}".format(len(broken_records))
                broken_records[name] = exc
                continue

            if migrated:
                yield migrated

    def _migrate_library_from_v3(self, lib):
        """
        Inplace migrate supplied library record and varify it.

        Assumes source record to be discarded anyway, as the method is part of loading a repo.

        :returns:
            Migrated and verified library record.
            None, if record is invalid.
        """
        if "load_order" in lib:
            del lib["load_order"]

        for release in lib.get("releases", []):
            release["python_versions"] = ["3.3"]

        return self._normalize_library(lib)

    def _normalize_library(self, lib):
        """
        Verify and add missing keys to supplied library record.

        Assumes source record to be discarded anyway, as the method is part of loading a repo.

        :returns:
            Normalized and verified library record.
            None, if record is invalid.
        """
        if "name" not in lib:
            id = len(self.broken_libraries)
            exc = ProviderException('No "name" specified!')
            self.broken_libraries["unknown-{}".format(id)] = exc
            return None

        if not is_valid_file_name(lib["name"]):
            self.broken_libraries[str(lib["name"])] = InvalidPackageNameException(lib["name"])
            return None

        valid_releases = []
        for release in lib.get("releases", []):
            # drop malformed releases
            if "url" in release and "version" in release:
                release["url"] = resolve_url(self.url, release["url"])
                if self._is_forbidden_url(release["url"]):
                    continue
                keep_only(release, allowed_url_release_keys)
                if not isinstance(release.get("date"), str):
                    release["date"] = "1970-01-01 00:00:00"

            elif "base" in release:
                release["base"] = resolve_url(self.url, release["base"])
                keep_only(release, allowed_raw_release_keys)

            else:
                continue

            # add defaults
            if "platforms" not in release:
                release["platforms"] = ["*"]
            elif isinstance(release["platforms"], str):
                release["platforms"] = [release["platforms"]]
            if "python_versions" not in release:
                release["python_versions"] = ["3.3"]
            elif isinstance(release["python_versions"], str):
                release["python_versions"] = [release["python_versions"]]
            if "sublime_text" not in release:
                release["sublime_text"] = "*"

            if is_valid_release(release):
                valid_releases.append(release)

        if not valid_releases:
            exc = ProviderException("No valid release branch!")
            self.broken_libraries[lib["name"]] = exc
            return None

        lib["releases"] = valid_releases
        migrate_authors(lib)

        if "last_modified" not in lib:
            lib["last_modified"] = latest_release_date(valid_releases)

        return normalize(lib, library_template)

    def _migrate_package_from_v2(self, pkg):
        """
        Inplace migrate supplied package record and varify it.

        Assumes source record to be discarded anyway, as the method is part of loading a repo.

        :returns:
            Migrated and verified package record.
            None, if record is invalid.
        """
        if "releases" not in pkg:
            pkg["releases"] = []

        valid_releases = []
        for release in pkg.get("releases", []):
            # add default sublime text version specifier
            if "sublime_text" not in release:
                release["sublime_text"] = "<3000"

            # rename 'details' to 'base', if present
            base = release.pop("details", None)
            if base is not None:
                url = urlparse(base)
                parts = url.path.split("/")[1:]  # strip first empty part

                # invalid url, needs at least /user/repo
                if len(parts) < 2:
                    continue

                if "github" in url.hostname:
                    # migrate https://github.com/user/repo/tags
                    # Note: tag-prefixes are not supported.
                    if len(parts) > 2 and parts[2] == "tags":
                        release["tags"] = True

                    # migrate https://github.com/user/repo/tree/{branch}
                    elif len(parts) > 3 and parts[2] == "tree":
                        release["branch"] = parts[3]

                    # stripped url if differs from global details item
                    base = "{scheme}://{hostname}/{user}/{repo}".format(
                        scheme=url.scheme, hostname=url.hostname, user=parts[0], repo=parts[1]
                    )
                    if base != pkg.get("details"):
                        release["base"] = base

                elif "bitbucket" in url.hostname:
                    # migrate https://github.com/user/repo#tags
                    # Note: tag-prefixes are not supported.
                    if url.fragment == "tags":
                        release["tags"] = True

                    # migrate https://github.com/user/repo/src/{branch}
                    elif len(parts) > 3 and parts[2] == "src":
                        release["branch"] = parts[3]

                    # stripped url if differs from global details item
                    base = "{scheme}://{hostname}/{user}/{repo}".format(
                        scheme=url.scheme, hostname=url.hostname, user=parts[0], repo=parts[1]
                    )
                    if base != pkg.get("details"):
                        release["base"] = base

                else:
                    release["base"] = base

                # a plain url refers to the default branch, see release_resolver
                if "tags" not in release and "branch" not in release:
                    release["branch"] = None

            valid_releases.append(release)

        pkg["releases"] = valid_releases

        return self._normalize_package(pkg)

    def _migrate_package_from_v3(self, pkg):
        """
        Inplace migrate supplied package record and varify it.

        Assumes source record to be discarded anyway, as the method is part of loading a repo.

        :returns:
            Migrated and verified package record.
            None, if record is invalid.
        """
        if "releases" in pkg:
            # schema v3 releases may specify dependencies, convert to libraries
            for release in pkg["releases"]:
                if "dependencies" in release:
                    release["libraries"] = release.pop("dependencies", [])

        return self._normalize_package(pkg)

    def _normalize_package(self, pkg):
        """
        Verify and add missing keys to supplied package record.

        Assumes source record to be discarded anyway, as the method is part of loading a repo.

        :returns:
            Normalized and verified package record.
            None, if record is invalid.
        """
        details_url = pkg.get("details")
        if not isinstance(details_url, str):
            # ignore invalid values, which would break the whole repository
            details_url = ""
            pkg.pop("details", None)

        if not pkg.get("name"):
            # resolve missing or empty name from code hoster's repository name
            # url of form https://host/user/repo
            try:
                url = urlparse(details_url)
                name = url.path.split("/")[2]
                pkg["name"] = unquote(name[:-4] if name.endswith(".git") else name)
            except IndexError:
                id = len(self.broken_packages)
                exc = ProviderException('Neither "name" nor "details" specified!')
                self.broken_packages["unknown-{}".format(id)] = exc
                # unable to resolve package name, skip it
                return None

        if not is_valid_file_name(pkg["name"]):
            self.broken_packages[str(pkg["name"])] = InvalidPackageNameException(pkg["name"])
            return None

        valid_releases = []
        for release in pkg.get("releases", []):
            # drop malformed releases
            if "url" in release and "version" in release:
                release["url"] = resolve_url(self.url, release["url"])
                if self._is_forbidden_url(release["url"]):
                    continue
                keep_only(release, allowed_url_release_keys)
                if not isinstance(release.get("date"), str):
                    release["date"] = "1970-01-01 00:00:00"

            elif "base" in release:
                release["base"] = resolve_url(self.url, release["base"])
                keep_only(release, allowed_raw_release_keys)

            elif details_url:
                keep_only(release, allowed_raw_release_keys)

            else:
                continue

            # add some defaults
            if "platforms" not in release:
                release["platforms"] = ["*"]
            elif isinstance(release["platforms"], str):
                release["platforms"] = [release["platforms"]]
            # no default, as ".python-version" of the package applies, if not specified
            if isinstance(release.get("python_versions"), str):
                release["python_versions"] = [release["python_versions"]]
            if "sublime_text" not in release:
                release["sublime_text"] = "*"

            if is_valid_release(release):
                valid_releases.append(release)

        if not valid_releases:
            exc = ProviderException("No valid release branch!")
            self.broken_packages[pkg["name"]] = exc
            return None

        pkg["releases"] = valid_releases
        migrate_authors(pkg)

        if isinstance(pkg.get("readme"), str):
            pkg["readme"] = update_url(resolve_url(self.url, pkg["readme"]), False)

        if "last_modified" not in pkg:
            pkg["last_modified"] = latest_release_date(valid_releases)

        previous_names = pkg.get("previous_names", [])
        if not isinstance(previous_names, list):
            previous_names = [previous_names]
        pkg["previous_names"] = [name for name in previous_names if isinstance(name, str)]

        return normalize(pkg, package_template)
