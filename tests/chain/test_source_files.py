import pytest

from ingest.chain.collect.mine import matching_scope
from ingest.chain.source_files import source_path


@pytest.mark.parametrize('path', ['a.py', 'a.pyi', 'a.pyx', 'a.pxd', 'a.js', 'a.jsx', 'a.ts', 'a.tsx',
    'a.c', 'a.h', 'a.cpp', 'a.hpp', 'a.C', 'a.cu', 'a.cuh', 'a.rs', 'a.go', 'a.rb', 'a.java',
    'a.php', 'a.f90', 'a.F', 'a.sh', 'tests/fixtures/source.cpp'])
def test_collected_languages(path):
    assert source_path(path)


@pytest.mark.parametrize('path', ['a.j2', 'a.md', 'a.eml', 'tests/a.json', 'a.yaml', 'a.ipynb',
    'a.xml', 'a.svg', 'a.html', 'a.css', 'a.sql', 'a.lua', 'Dockerfile', 'script'])
def test_unlisted_types_are_not_sources(path):
    assert not source_path(path)


def test_directory_exclusions_are_separate_from_source_allowlist():
    for path in ['vendor/a.c', 'nested/node_modules/a.js']:
        assert source_path(path)
        assert not matching_scope(path)
    assert matching_scope('docs/example.py')
    assert matching_scope('tests/test_a.py')
    assert not matching_scope('tests/file.eml')
