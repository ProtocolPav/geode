from pathlib import Path

from src.parsing import default_parsers, parse_line
from src.runtimes.bds import BdsRuntime

FIXTURES = Path(__file__).parent / 'fixtures'


def events(log: str) -> list[tuple[str, tuple]]:
    """
    Replays a log, following the status like BedrockServer does: a backup starts just before the
    'Saving...' line (Geode sends save hold) and ends when the world resumes.
    """
    parsers = default_parsers()
    status = 'started'
    found = []
    for raw in (FIXTURES / log).read_text().splitlines():
        line = BdsRuntime().message(raw)
        if line.startswith('Saving'):
            status = 'backup'
        parsed = parse_line(parsers, line, status)
        if parsed:
            found.append((parsed.name, parsed.args))
            if parsed.name == 'backup.resume':
                status = 'started'
    return found


def test_bds_log_events_in_order():
    names = [name for name, _ in events('bds.log')]
    assert names == ['server.start', 'backup.hold', 'backup.query', 'backup.resume']


def test_backup_query_file_list():
    args = dict(events('bds.log'))['backup.query']
    assert ('Everthorn/db/000005.ldb', '2048') in args
    assert ('Everthorn/level.dat', '3000') in args
    assert len(args) == 5


def test_backup_query_is_not_printed():
    parsed = parse_line(default_parsers(), 'Everthorn/level.dat:3000', 'backup')
    assert parsed.name == 'backup.query' and not parsed.propagate


def test_plain_lines_do_not_match():
    parsers = default_parsers()
    for line in ['Level Name: Everthorn', '[Scripting] [Amethyst] Loaded 14 features', '']:
        assert parse_line(parsers, line) is None


def test_backup_lines_ignored_outside_a_backup():
    parsers = default_parsers()
    for line in ['Everthorn/level.dat:3000', 'Saving...', 'Changes to the world are resumed.']:
        assert parse_line(parsers, line, 'started') is None


def test_name_colon_number_is_not_a_file_list_outside_a_backup():
    # Any "name:number" line looks like the save query file list, so it only counts during a backup
    parsers = default_parsers()
    assert parse_line(parsers, 'Players online:3', 'started') is None
    assert parse_line(parsers, 'Players online:3', 'backup').name == 'backup.query'
