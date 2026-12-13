from pathlib import Path

from src.parsing import default_parsers, parse_line
from src.runtimes.bds import BdsRuntime

FIXTURES = Path(__file__).parent / 'fixtures'


def events(log: str) -> list[tuple[str, tuple]]:
    parsers = default_parsers()
    found = []
    for raw in (FIXTURES / log).read_text().splitlines():
        parsed = parse_line(parsers, BdsRuntime().message(raw))
        if parsed:
            found.append((parsed.name, parsed.args))
    return found


def test_bds_log_events_in_order():
    names = [name for name, _ in events('bds.log')]
    assert names == ['server.start', 'backup.hold', 'backup.query', 'backup.resume', 'server.stop']


def test_backup_query_file_list():
    args = dict(events('bds.log'))['backup.query']
    assert ('Everthorn/db/000005.ldb', '2048') in args
    assert ('Everthorn/level.dat', '3000') in args
    assert len(args) == 5


def test_backup_query_is_not_printed():
    parsed = parse_line(default_parsers(), 'Everthorn/level.dat:3000')
    assert parsed.name == 'backup.query' and not parsed.propagate


def test_plain_lines_do_not_match():
    parsers = default_parsers()
    for line in ['Level Name: Everthorn', '[Scripting] [Amethyst] Loaded 14 features', '']:
        assert parse_line(parsers, line) is None
