"""Docker naming and label rules shared with the docker shim: image tags, container names, instance labels."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from pathlib import Path

INSTANCE_LABEL = 'ingest.instance'  # stamped by the docker shim on the builds of stage images
_TAG_UNSAFE = re.compile(r'[^a-zA-Z0-9_.-]+')
_MAX_TAG_LEN = 128  # Docker's tag limit

# Images are `<stage prefix>:<tag>` (the instance id made docker-safe), containers `<stage prefix>-<tag>`.
logger = logging.getLogger(__name__)

LANES = {
    'chain': {'test': 'ingest-chain-build', 'verify': 'ingest-chain-verify', 'build': 'ingest-chain-build'},   # the build stage
    'synth': {'test': 'ingest-chain-synth', 'verify': 'ingest-chain-synth-verify', 'build': 'ingest-chain-synth'},   # the synth stage
}
INSTANCE_ID_ENV = 'INGEST_INSTANCE_ID'  # with LANE_ENV, arms the docker shim's naming guard inside agent containers
LANE_ENV = 'INGEST_LANE'


def instance_tag(instance_id: str) -> str:
    """The tag of an instance's images: its id made docker-safe. The docker shim derives the same name."""
    tag = _TAG_UNSAFE.sub('__', instance_id or '').strip('._-').lower()
    if not tag:
        return 'task'
    if len(tag) > _MAX_TAG_LEN:
        digest = hashlib.sha256((instance_id or '').encode()).hexdigest()[:8]
        tag = f'{tag[: _MAX_TAG_LEN - 9]}-{digest}'
    return tag


def remove_untagged_leaks(instance_id: str) -> int:
    """Delete this instance's untagged images; returns how many. A retry that reuses a tag strips it off the previous
    build, which no `reference=` filter matches any more; the INSTANCE_LABEL the shim stamps survives the untagging.
    Images that still carry a tag are never touched."""
    tag = instance_tag(instance_id)
    listed = subprocess.run(
        ['docker', 'images', '-a', '--no-trunc', '-q', '--filter', f'label={INSTANCE_LABEL}'],
        check=False, capture_output=True, text=True,
    )
    ids = sorted(set((listed.stdout or '').split()))
    if not ids:
        return 0
    # check=False: ids a concurrent run already removed just error individually on stderr
    inspected = subprocess.run(
        ['docker', 'image', 'inspect', '--format',
         '{{.Id}}\t{{index .Config.Labels "' + INSTANCE_LABEL + '"}}\t{{len .RepoTags}}', *ids],
        check=False, capture_output=True, text=True,
    )
    doomed = []
    for line in (inspected.stdout or '').splitlines():
        parts = line.split('\t')
        if len(parts) != 3:
            continue
        image_id, value, tags_left = parts
        # `tag-`, not `tag`: another instance's id may extend ours
        if tags_left == '0' and (value == tag or value.startswith(tag + '-')):
            doomed.append(image_id)
    if doomed:
        subprocess.run(['docker', 'rmi', '-f', *doomed], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return len(doomed)


def remove_labeled_containers(instance_id: str) -> int:
    """Remove every container whose image carries this instance's INSTANCE_LABEL, whatever name the agent gave it;
    returns how many."""
    tag = instance_tag(instance_id)
    listed = subprocess.run(
        ['docker', 'ps', '-aq', '--filter', f'label={INSTANCE_LABEL}'],
        check=False, capture_output=True, text=True,
    )
    ids = sorted(set((listed.stdout or '').split()))
    if not ids:
        return 0
    inspected = subprocess.run(
        ['docker', 'inspect', '--format', '{{.Id}}\t{{index .Config.Labels "' + INSTANCE_LABEL + '"}}', *ids],
        check=False, capture_output=True, text=True,
    )
    doomed = []
    for line in (inspected.stdout or '').splitlines():
        parts = line.split('\t')
        if len(parts) == 2 and (parts[1] == tag or parts[1].startswith(tag + '-')):
            doomed.append(parts[0])
    if doomed:
        subprocess.run(['docker', 'rm', '-f', *doomed], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return len(doomed)


def persist_image(image: str, store: Path) -> Path | None:
    """`docker save | zstd` the image to <store>/<tag>.tar.zst; None when it failed. An existing archive is kept."""
    final = Path(store) / f"{image.split(':', 1)[1]}.tar.zst"
    if final.exists():
        return final
    tmp = final.parent / f'{final.name}.tmp.{os.getpid()}'
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open('wb') as sink:
            save = subprocess.Popen(['docker', 'save', image], stdout=subprocess.PIPE)
            comp = subprocess.Popen(['zstd', '-3', '-T8', '-q'], stdin=save.stdout, stdout=sink)
            save.stdout.close()  # let zstd see EOF if docker save dies
            comp_rc = comp.wait(timeout=900)
            save_rc = save.wait(timeout=60)
        if comp_rc == 0 and save_rc == 0:
            tmp.rename(final)
            return final
        logger.warning('image persist failed for %s (save rc=%s, zstd rc=%s)', image, save_rc, comp_rc)
    except Exception as exc:
        logger.warning('image persist failed for %s: %s', image, exc)
    tmp.unlink(missing_ok=True)
    return None


def task_image_name(instance_id: str, lane: str) -> str:
    """The image an instance's agent builds: `<stage prefix>:<tag>`."""
    return f'{LANES[lane]["test"]}:{instance_tag(instance_id)}'


def task_container_name(instance_id: str, lane: str) -> str:
    """Name stem of the containers an instance starts: its image ref with a dash in place of the colon. Agents and the
    check scripts append `-<suffix>`."""
    return f'{LANES[lane]["test"]}-{instance_tag(instance_id)}'


def task_image_reference_filters(instance_id: str, lane: str) -> list[str]:
    """`docker images --filter reference=` values matching every image of this instance. `<tag>-*`, not `<tag>*`:
    another instance's id may extend ours."""
    tag = instance_tag(instance_id)
    return [
        f'reference={LANES[lane]["test"]}:{tag}',
        f'reference={LANES[lane]["test"]}:{tag}-*',
        f'reference={LANES[lane]["verify"]}:{tag}',
    ]


def agent_naming_env(instance_id: str, lane: str) -> dict[str, str]:
    """The environment that tells the docker shim which names an agent may create."""
    return {INSTANCE_ID_ENV: instance_id, LANE_ENV: lane}
