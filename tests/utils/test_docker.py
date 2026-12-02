import re
from fnmatch import fnmatch

from ingest.utils.docker import (
    agent_naming_env,
    instance_tag,
    task_container_name,
    task_image_name,
    task_image_reference_filters,
)


def test_docker_names():
    assert task_container_name('A/B_c', 'chain') == 'ingest-chain-build-a__b_c'


def test_container_names_carry_no_colon():
    # Image refs are `<prefix>:<tag>`; a container name taken from one verbatim would be rejected by docker.
    assert ':' not in task_container_name('pallets__click_8.1.0_8.2.0', 'chain')


def test_task_image_filters_cover_suffixes_without_touching_longer_ids():
    filters = task_image_reference_filters('pre-commit__pre-commit_3.0.0_4.0.0', 'chain')
    assert filters == [
        'reference=ingest-chain-build:pre-commit__pre-commit_3.0.0_4.0.0',
        'reference=ingest-chain-build:pre-commit__pre-commit_3.0.0_4.0.0-*',
        'reference=ingest-chain-verify:pre-commit__pre-commit_3.0.0_4.0.0',
    ]
    # The literal dash keeps the images of an instance whose id extends this one out of the filter.
    globs = [f.removeprefix('reference=') for f in filters]
    assert not any(fnmatch(task_image_name('pre-commit__pre-commit_3.0.0_4.0.01', 'chain'), g) for g in globs)
    assert any(fnmatch('ingest-chain-build:pre-commit__pre-commit_3.0.0_4.0.0-env', g) for g in globs)


def expected_tag(value: str) -> str:
    """The rule spelled out: runs of unsafe characters become `__`, edge punctuation goes, lower case."""
    return re.sub(r'[^a-zA-Z0-9_.-]+', '__', value).strip('._-').lower()


def test_instance_tag_follows_the_rule():
    for instance_id in (
        'huggingface/peft_0.13.0_0.14.0',
        'Org/Repo#123',
        'NVIDIA__MatX_0.8.0_0.9.0',
        'pallets__click_8.1.0_8.2.0',  # already tag-safe
    ):
        assert instance_tag(instance_id) == expected_tag(instance_id)


def test_instance_tag_degenerate_and_overlong_ids():
    assert instance_tag('///') == 'task'
    assert instance_tag('') == 'task'
    tag = instance_tag('x' * 200)
    assert len(tag) == 128 and tag.startswith('x')


def test_each_stage_has_its_own_prefixes():
    assert task_image_name('pandas-dev__pandas_2.0.0', 'chain') == 'ingest-chain-build:pandas-dev__pandas_2.0.0'
    assert task_image_name('pandas-dev__pandas_2.0.0', 'synth') == 'ingest-chain-synth:pandas-dev__pandas_2.0.0'
    assert task_image_reference_filters('o__r_1.0', 'chain') == [
        'reference=ingest-chain-build:o__r_1.0', 'reference=ingest-chain-build:o__r_1.0-*', 'reference=ingest-chain-verify:o__r_1.0']
    assert task_container_name('pandas-dev__pandas_2.0.0', 'synth') == 'ingest-chain-synth-pandas-dev__pandas_2.0.0'
    assert agent_naming_env('x', 'chain') == {'INGEST_INSTANCE_ID': 'x', 'INGEST_LANE': 'chain'}
