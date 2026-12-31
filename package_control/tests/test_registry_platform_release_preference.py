import sublime

from ._fakes import OLD, release
from ._registry import REPOSITORY, RegistryTestCase, package


class PlatformReleasePreferenceTests(RegistryTestCase):

    def test_platform_specific_releases_are_preferred(self):
        def build(url, *platforms, version='1.0.0'):
            return dict(release(version, OLD), url=url, platforms=list(platforms))

        releases = [
            build('any', '*'),
            build('os', sublime.platform()),
            build('arch', '{}-{}'.format(sublime.platform(), sublime.arch())),
            build('newer', '*', version='1.0.1'),
        ]
        self.add_repository(REPOSITORY, package('a', *releases), libraries=[package('a', *releases)])
        registry = self.registry(repositories=[REPOSITORY])
        for record in (registry.get_package('a'), registry.get_library('a')):
            urls = [r['url'].rpartition('/')[-1] for r in record['releases']]
            self.assertEqual(['newer', 'arch', 'os', 'any'], urls)
