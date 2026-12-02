"""The command tree itself: the stage commands live in the `chain` group and none leaks to the root."""

import pytest

from ingest.cli import main


def test_ungrouped_command_is_rejected(capsys):
    # stage commands live under `chain`
    with pytest.raises(SystemExit):
        main(['build', '--base-url', 'x'])
    assert 'invalid choice' in capsys.readouterr().err


def test_group_without_a_subcommand_is_rejected():
    with pytest.raises(SystemExit):
        main(['chain'])


def test_terminal_logging_shows_status_lines_and_warnings_but_not_info(capsys):
    # the terminal shows the pool's status lines and WARNING+; module INFO only with -v
    import logging
    from ingest.cli import _configure_logging

    _configure_logging(verbose=False)
    logging.getLogger('ingest.pool').info('[1/2/3] RUN acme__lib_1.0.0_2.0.0')
    logging.getLogger('ingest.scaffolds.codex').info('Running codex in /tmp/x (model=m, timeout=60s)')
    logging.getLogger('ingest.scaffolds.runner').warning('BRAKE 8 consecutive provider errors')
    captured = capsys.readouterr()
    shown = captured.out + captured.err  # tqdm.write targets stdout
    assert 'RUN acme__lib_1.0.0_2.0.0' in shown
    assert 'BRAKE 8 consecutive provider errors' in shown
    assert 'Running codex' not in shown

    _configure_logging(verbose=True)
    logging.getLogger('ingest.scaffolds.codex').info('Running codex in /tmp/x (model=m, timeout=60s)')
    captured = capsys.readouterr()
    assert 'Running codex' in captured.out + captured.err
