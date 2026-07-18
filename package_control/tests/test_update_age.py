from unittest import mock

import unittesting

from .. import library
from ..release_age import ReleaseAgePolicy
from ._fakes import FRESH, OLD, PYTHON, fake_manager, fake_runner, package, release

DAY = ReleaseAgePolicy(24)


class InstalledLibrary:
    def __init__(self, version):
        self.dist_info = mock.Mock()
        self.dist_info.read_metadata.return_value = {"version": version}

    def is_managed(self):
        return True


class PackageAgeTests(unittesting.AsyncTestCase):
    def manager(self, *releases):
        return fake_manager(installed={"a": "1.0.0"}, packages=[package("a", *releases)])

    async def upgrade_versions(self, manager):
        runner = fake_runner(manager, mock.Mock())
        tasks = await runner.create_package_tasks(actions=(runner.UPGRADE,))
        return [str(task.available_version) for task in tasks]

    async def test_no_update_while_release_is_too_young(self):
        manager = self.manager(release("2.0.0", FRESH))
        with manager.restrict_releases(DAY):
            self.assertEqual([], await self.upgrade_versions(manager))
        self.assertEqual(["2.0.0"], await self.upgrade_versions(manager))

    async def test_offers_newest_mature_release(self):
        manager = self.manager(release("3.0.0", FRESH), release("2.0.0", OLD))
        with manager.restrict_releases(DAY):
            self.assertEqual(["2.0.0"], await self.upgrade_versions(manager))
            await manager.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], manager.downloads)

    async def test_install_package_holds_back_young_update(self):
        manager = self.manager(release("2.0.0", FRESH))
        with manager.restrict_releases(DAY):
            self.assertFalse(await manager.install_package("a"))
        self.assertEqual([], manager.downloads)

    async def test_fresh_install_is_not_restricted(self):
        manager = fake_manager(packages=[package("a", release("2.0.0", FRESH))])
        with manager.restrict_releases(DAY):
            await manager.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], manager.downloads)


class LibraryAgeTests(unittesting.AsyncTestCase):
    async def install(self, installed, *releases):
        manager = fake_manager(libraries=[package("lib", *releases)])
        lib = library.Library("lib", PYTHON)
        found = InstalledLibrary(installed) if installed else None
        with mock.patch.object(library, "find_installed", return_value=found):
            with manager.restrict_releases(DAY):
                result = await manager.install_library(lib)
        return result, manager.downloads

    async def test_young_update_is_held_back_without_error(self):
        self.assertEqual((True, []), await self.install("1.0.0", release("2.0.0", FRESH)))

    async def test_newest_mature_update_is_used(self):
        _, downloads = await self.install("1.0.0", release("3.0.0", FRESH), release("2.0.0", OLD))
        self.assertEqual(["https://example.com/2.0.0.zip"], downloads)

    async def test_never_downgrades_to_a_mature_release(self):
        result = await self.install("2.0.0", release("3.0.0", FRESH), release("1.0.0", OLD))
        self.assertEqual((True, []), result)

    async def test_missing_library_is_not_restricted(self):
        _, downloads = await self.install(None, release("2.0.0", FRESH))
        self.assertEqual(["https://example.com/2.0.0.zip"], downloads)
