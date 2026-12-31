import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class RepositoryPackageNameMapTests(RegistryTestCase):

    def test_package_name_map(self):
        details = {'details': 'https://github.com/user/from-details', 'releases': [release('1.0.0', OLD)]}
        self.add_repository(REPOSITORY, package('named'), details, package('other'), includes=['./b.json'])
        self.add_repository('https://example.com/b.json', package('included'))
        # records cached by channels are not mapped
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'packages_cache': {'https://example.org': [package('cached')]},
        }).encode('utf-8')
        name_map = {name: name.upper() for name in ('named', 'from-details', 'included', 'cached')}
        registry = self.registry([CHANNEL], [REPOSITORY], package_name_map=name_map)
        self.assertEqual({'NAMED', 'FROM-DETAILS', 'INCLUDED', 'cached', 'other'}, registry.get_package_names())
        self.assertEqual('NAMED', registry.get_package('NAMED')['name'])
