import json
from concurrent import futures

from ..download_manager import http_get, resolve_url, update_url
from .bitbucket_provider import BitBucketProvider
from .github_provider import GitHubProvider
from .gitlab_provider import GitLabProvider
from .provider_exception import InvalidChannelFileException, ProviderException
from .repository_provider import RepositoryProvider
from .schema_version import SchemaVersion

MAX_THREADS = 10


def fetch_all(providers):
    """
    Fetch the data of multiple providers concurrently

    Providers finish in arbitrary order, so their records are to be merged after
    all of them are fetched.

    :param providers:
        An iterable of ``BaseProvider`` instances
    """

    providers = list(providers)
    if len(providers) < 2:
        for provider in providers:
            provider.fetch()
        return

    with futures.ThreadPoolExecutor(max_workers=min(MAX_THREADS, len(providers))) as executor:
        # consume the results to re-raise exceptions of worker threads
        list(executor.map(lambda provider: provider.fetch(), providers))


def channel_provider_for(url, settings):
    for provider_class in [ChannelProvider]:
        if provider_class.match_url(url):
            return provider_class(url, settings)
    return None


def repo_provider_for(url, settings):
    for provider_class in (BitBucketProvider, GitHubProvider, GitLabProvider, RepositoryProvider):
        if provider_class.match_url(url):
            return provider_class(url, settings)
    return None


class ChannelProvider(RepositoryProvider):
    """
    A provider for package and library records from package control channels.

    A channel represents a list of repositories.

    A repository can be any source supported by a `BaseProvider`
    subclass. Most commonly, it is a json file with metadata about packages and
    libraries. Metadata provide information about how to retrieve version
    information and download assets.

    Up to this point a channel is equal to a json repository with `"includes"`,
    except it using `"repositories"` key instead.

    What makes a channel unique are its...

    1. ability to list code hoster repositories via GitHubRepository etc.
    2. `packages_cache` and `libraries_cache` dictionaries, which contain lists
       of resolved package and library metadata for each listed repository. A
       resolved package/library exclusively provides release information with
       "version" and "url" keys for direct download.

    Those are most commonly provided by a crawler application to avoid each
    client individually reaching out to code hosters to get required data for
    all packages.

    Note: Cached meta data are untrusted and thus sanetized and validated by
    RepositoryProvider's methods for security reasons.

    If `"repositories"` list contains unresolved package information, Package
    Control can fallback to them in order to retrieve a full list of available
    versions for individual packages on demand.

    :param url:
        The URL of the channel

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

    __slots__ = ["repositories"]

    def __init__(self, url, settings):
        super().__init__(url, settings)
        self.repositories = []

    def get_repositories(self):
        """
        The URLs of all repositories listed by the channel

        :return:
            A list of absolute URLs
        """
        self.ensure_fetched()
        return self.repositories

    def _fetch(self):
        """
        Retrieves and loads the JSON for other methods to use

        :raises:
            InvalidChannelFileException: when parsing or validation file content fails
            ProviderException: when an error occurs trying to open a file
            DownloaderException: when an error occurs trying to open a URL
        """
        json_string = http_get(self.url, self.settings, "Error downloading channel.")

        try:
            self._parse(json.loads(json_string.decode("utf-8")))
        except InvalidChannelFileException:
            raise
        except Exception as exc:
            raise InvalidChannelFileException(self, "parsing JSON failed! {}".format(exc)) from None

    def _parse(self, content):
        try:
            schema_version = SchemaVersion(content["schema_version"])
        except KeyError:
            raise InvalidChannelFileException(self, 'the "schema_version" JSON key is missing.') from None

        if "repositories" not in content:
            raise InvalidChannelFileException(self, 'the "repositories" JSON key is missing.')

        repo_urls = content["repositories"]
        if not isinstance(repo_urls, list):
            raise InvalidChannelFileException(self, '"repositories" must be a list.')

        if schema_version.major < 3:
            libs = {}
            pkgs = content.get("packages_cache", {})
            migrate_lib = self._normalize_library
            migrate_pkg = self._migrate_package_from_v2
        elif schema_version.major < 4:
            libs = content.get("dependencies_cache", {})
            pkgs = content.get("packages_cache", {})
            migrate_lib = self._migrate_library_from_v3
            migrate_pkg = self._migrate_package_from_v3
        else:
            libs = content.get("libraries_cache", {})
            pkgs = content.get("packages_cache", {})
            migrate_lib = self._normalize_library
            migrate_pkg = self._normalize_package

        debug = self.settings.get("debug", False)

        def absolute_url(url):
            try:
                return update_url(resolve_url(self.url, url.strip()), debug)
            except Exception:
                # invalid ones are reported below
                return url

        # Repositories and cache keys may be relative to the channel.
        # Make them absolute to be able to compare them.
        repo_urls = [absolute_url(url) for url in repo_urls]
        libs = {absolute_url(url): records for url, records in libs.items()}
        pkgs = {absolute_url(url): records for url, records in pkgs.items()}

        # neither read local files nor use cached records of them for remote channels
        for repo_url in [url for url in repo_urls if self._is_forbidden_url(url)]:
            self.failed_sources[repo_url] = ProviderException(
                "{} is a local file referenced by a remote channel.".format(repo_url)
            )
            repo_urls.remove(repo_url)

        self.repositories = [url for url in repo_urls if isinstance(url, str)]

        # fetch uncached repositories
        repo_providers = {}
        for repo_url in repo_urls:
            if not isinstance(repo_url, str):
                self.failed_sources[str(repo_url)] = ProviderException(
                    "{} is not a supported repository.".format(repo_url)
                )
                continue

            if repo_url not in libs and repo_url not in pkgs:
                try:
                    url = update_url(resolve_url(self.url, repo_url.strip()), debug)
                except Exception as exc:
                    self.failed_sources[repo_url] = exc
                    continue
                repo_provider = repo_provider_for(url, self.settings)
                if repo_provider:
                    repo_providers[repo_url] = repo_provider
                else:
                    self.failed_sources[repo_url] = ProviderException(
                        "{} is not a supported repository.".format(repo_url)
                    )

        fetch_all(repo_providers.values())

        # Merge in strict order. Cached records take priority over those of
        # repositories, which are listed by this channel, so add them last.
        for repo_url in reversed(repo_urls):
            if not isinstance(repo_url, str):
                continue

            if repo_url in repo_providers:
                self.update(repo_providers[repo_url])

        for repo_url in reversed(repo_urls):
            if not isinstance(repo_url, str):
                continue

            if repo_url not in repo_providers:
                updated_repo_url = update_url(repo_url.strip(), debug)
                records = libs.get(repo_url, [])
                for lib in self._migrate_records(records, migrate_lib, self.broken_libraries):
                    lib["source"] = updated_repo_url
                    self.add_library(lib)
                records = pkgs.get(repo_url, [])
                for pkg in self._migrate_records(records, migrate_pkg, self.broken_packages):
                    pkg["source"] = updated_repo_url
                    pkg["homepage"] = pkg["homepage"] or pkg["details"] or updated_repo_url
                    self.add_package(pkg)
