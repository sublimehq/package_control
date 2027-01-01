"""
Looks up downloadable releases of records, which were read from repositories

Releases using "tags", "branch" or "asset" keys are looked up via the API of
code hosters. As requests to those are rate limited, only records, which are
actually going to be used, should be resolved.
"""

from concurrent import futures

from ..clients.bitbucket_client import BitBucketClient
from ..clients.github_client import GitHubClient
from ..clients.gitlab_client import GitLabClient
from ..clients.pypi_client import PyPiClient
from ..download_manager import resolve_url
from ..selectors import is_compatible_platform, is_compatible_python, is_compatible_version
from .channel_provider import MAX_THREADS
from .provider_exception import ProviderException
from .repository_provider import latest_release_date


def is_unresolved(release, is_library):
    """
    Whether a release needs to be looked up

    Incompatible ones are not used anyway, so don't waste API calls on them.

    :param release:
        A release dict of a normalized package or library record

    :param is_library:
        Whether ``release`` belongs to a library
    """
    return (
        "url" not in release
        and is_compatible_platform(release["platforms"])
        and is_compatible_version(release["sublime_text"])
        and (not is_library or is_compatible_python(release["python_versions"]))
    )


def resolve_records(records, is_library, settings):
    """
    Inplace resolve releases of multiple records concurrently

    :param records:
        A dict of normalized package or library records by name

    :param is_library:
        Whether ``records`` are libraries

    :param settings:
        A dict containing configuration for API and http clients

    :return:
        A dict of exceptions by name of records, which couldn't be resolved
    """
    def resolve(item):
        name, record = item
        try:
            resolve_record(record, is_library, settings)
        except Exception as exc:
            return name, exc
        return name, None

    return {name: exc for name, exc in map_concurrently(resolve, sorted(records.items())) if exc}


def map_concurrently(function, items):
    """
    Call ``function`` for each of the ``items``, using multiple threads

    :return:
        A list of results in the order of ``items``
    """
    if len(items) < 2:
        return list(map(function, items))

    with futures.ThreadPoolExecutor(max_workers=min(MAX_THREADS, len(items))) as executor:
        return list(executor.map(function, items))


def resolve_record(record, is_library, settings):
    """
    Inplace resolve releases of a package or library record

    :param record:
        A normalized package or library record

    :param is_library:
        Whether ``record`` is a library record

    :param settings:
        A dict containing configuration for API and http clients

    :raises:
        DownloaderException: when there is an error downloading
        ClientException: when there is an error parsing a response
        ProviderException: when releases are invalid or none can be found
    """
    client_classes = (GitHubClient, GitLabClient, BitBucketClient)
    if is_library:
        client_classes += (PyPiClient,)
    clients = [client_class(settings) for client_class in client_classes]

    def query(method, url, *args):
        for client in clients:
            result = getattr(client, method)(url, *args)
            if result is not None:
                return result
        return None

    releases = []
    unresolved = []
    for release in record["releases"]:
        (unresolved if is_unresolved(release, is_library) else releases).append(release)

    if not unresolved:
        return

    details = record.get("details")
    if details:
        details = resolve_url(record["source"], details)
        # complete missing information from code hoster
        if not (record["author"] and record["description"]):
            info = query("repo_info", details) or {}
            for key in ("author", "description", "homepage", "readme", "issues", "donate"):
                if not record[key]:
                    record[key] = info.get(key)

    assets = {}
    downloads = []
    for release in unresolved:
        template = dict(release)
        base = template.pop("base", None) or details
        asset = template.pop("asset", None)
        tags = template.pop("tags", None)
        has_branch = "branch" in template
        branch = template.pop("branch", None)
        tag_prefix = None if tags is True else tags

        if not base:
            raise ProviderException('No "base" or "details" specified!')

        if asset:
            if branch:
                raise ProviderException('Illegal "asset" key for branch based release!')
            # evaluate all assets of a repository with a single API call
            assets.setdefault((base, tag_prefix), []).append((asset, template))
            continue

        if tags:
            result = query("download_info_from_tags", base, tag_prefix)
        elif branch:
            result = query("download_info_from_branch", base, branch)
        elif has_branch:
            # migrated from schema 2, the url tells what to download
            result = query("download_info", base)
        else:
            raise ProviderException('Missing "branch", "tags" or "url" key!')

        if result is None:
            raise ProviderException('Invalid "base" value "{}"!'.format(base))

        downloads.extend((download, template) for download in result or [])

    for (base, tag_prefix), asset_templates in assets.items():
        result = query("download_info_from_releases", base, asset_templates, tag_prefix)
        if result is None:
            raise ProviderException('Invalid "base" value "{}"!'.format(base))

        downloads.extend((download, {}) for download in result or [])

    for download, template in downloads:
        download.update(template)
        releases.append(download)

    if not any(
        "url" in release
        and is_compatible_platform(release["platforms"])
        and is_compatible_version(release["sublime_text"])
        and (not is_library or is_compatible_python(release["python_versions"]))
        for release in releases
    ):
        raise ProviderException("No releases found!")

    record["releases"] = releases

    if not is_library and not record["last_modified"]:
        record["last_modified"] = latest_release_date(releases)
