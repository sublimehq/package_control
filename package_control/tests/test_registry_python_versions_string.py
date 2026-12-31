from ._fakes import OLD, PYTHON, release
from ._registry import REPOSITORY, RegistryTestCase, package


class PythonVersionsStringTests(RegistryTestCase):

    def test_python_versions_string(self):
        library = package('a', dict(release('1.0.0', OLD), python_versions=PYTHON))
        self.add_repository(REPOSITORY, libraries=[library])
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual([PYTHON], registry.get_library('a')['releases'][0]['python_versions'])
