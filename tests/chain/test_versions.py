from packaging.version import Version

from ingest.chain.collect.versions import parse_tag, slice_changelog, version_in_name, version_text, versions_in


def test_parse_tag_is_packaging_parse():
    assert parse_tag('v2.0.0') == Version('2.0.0') and parse_tag('2024.01.0').major == 2024
    assert parse_tag('v2.0.0rc1').is_prerelease and parse_tag('2.0.0.post1') > Version('2.0.0')
    assert parse_tag('nightly') is None and parse_tag('rel-3.1.4') is None and parse_tag('langchain==1.3.13') is None


def test_version_in_docs_file_name():
    assert version_in_name('v1.0.rst') == Version('1.0.0')  # PEP 440: trailing zeros do not matter
    assert version_in_name('2.0.0-notes.rst') == Version('2.0.0') and version_in_name('v2_0_0.md') == Version('2.0.0')
    assert version_in_name('whats-new.rst') is None and version_in_name('CHANGELOG.md') is None


def test_slice_changelog_markdown_and_rst():
    md = "# Log\n\n## [2.0.0] - 2026-01-01\n- big new thing\n- another\n\n## [1.9.0]\n- old\n"
    assert 'big new thing' in slice_changelog(md, '2.0.0')
    assert 'old' not in slice_changelog(md, Version('2.0.0'))
    rst = "Version 2.0.0\n-------------\n\nAdded lockfiles.\n\nVersion 1.9.0\n-------------\n\nolder\n"
    section = slice_changelog(rst, 'v2.0.0')
    assert 'Added lockfiles' in section and 'older' not in section
    assert slice_changelog(md, '9.9.9') == ''


def test_header_scanner_handles_common_changelog_styles():
    assert versions_in('## [2.0.0] - 2026-01-01') == [Version('2.0.0'), Version('2026.1.1')]
    text = "Overline\n========\n\nScrapy 2.0 (2020-03-03)\n-----------------------\n\n* new\n\n2.0.0rc1 (2020-02-20)\n---------------------\n\n* rc\n\nScrapy 1.8.0 (2019-10-28)\n-------------------------\n\n* old\n"
    section = slice_changelog(text, '2.0.0')  # header says 2.0, PEP 440 equality makes it 2.0.0
    assert section.startswith('Scrapy 2.0') and '* new' in section and '* rc' in section and '* old' not in section  # rc1 belongs to 2.0.0
    assert slice_changelog('#!/bin/bash\n# not a header\n', '1.0') == ''


def test_version_text_is_uniform_and_round_trips():
    assert version_text(Version('2.0')) == '2.0.0' and version_text(Version('v2.0.0')) == '2.0.0'
    assert version_text(Version('2.0.0rc1')) == '2.0.0rc1' and version_text(Version('2.0.0.post1')) == '2.0.0.post1'
    assert version_text(Version('2024.1')) == '2024.1.0' and version_text(Version('1.2.3.4')) == '1.2.3.4'
    for text in ('2.0', 'v2.0.0rc1', '2.0.0.post1', '1.2.3.4+local'):
        assert Version(version_text(Version(text))) == Version(text)


def test_slice_includes_prerelease_sections_of_the_target():
    text = "## v2.0 (2023-06-30)\n- final\n\n## v2.0b3 (2023-06-16)\n- beta three\n\n## v2.0.1 (2023-07-04)\n- patch\n\n## v1.10 (2023-01-01)\n- old\n"
    section = slice_changelog(text, '2.0.0')
    assert '- final' in section and '- beta three' in section and '- patch' not in section and '- old' not in section
