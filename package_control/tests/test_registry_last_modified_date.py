from ._fakes import release
from ._registry import REPOSITORY, RegistryTestCase, package


class LastModifiedDateTests(RegistryTestCase):

    def test_last_modified(self):
        dates = ('2020-01-01 00:00:00', '2022-01-01 00:00:00', None, '2021-01-01 00:00:00')
        releases = [release('1.0.{}'.format(i), date) for i, date in enumerate(dates)]
        self.add_repository(REPOSITORY, package('a', *releases))
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual('2022-01-01 00:00:00', registry.get_package('a')['last_modified'])
