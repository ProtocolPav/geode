import re
from dataclasses import dataclass

from src.models import EventParser


SAVING = ('backup', 'map_update')


@dataclass
class ParsedLine:
    name: str
    args: tuple
    propagate: bool


def default_parsers() -> list[EventParser]:
    """
    The console lines Geode reacts to. Player events (joins, leaves, chat) belong to Amethyst,
    so Geode only parses lifecycle and backup lines. Stops and crashes come from the process exit code.
    """
    return [
        # Server Events
        # Endstone may print a logger name first, e.g. "[Server] Server started."
        EventParser('server.start', re.compile(r'^(?:\[[^\]]+\] )?Server started', re.IGNORECASE)),

        # Backup Events, only while a backup or map render holds saves. Outside one, a line such as a
        # timestamp ("12:00") would otherwise look like the save query file list.
        EventParser('backup.hold', re.compile(r'Saving', re.IGNORECASE), statuses=SAVING),
        EventParser('backup.hold.error', re.compile(r'The command is already running', re.IGNORECASE), statuses=SAVING),
        EventParser('backup.query', re.compile(r'(?:^|,\s*)([^:]+):(\d+)(?=\s*(?:,|$))', re.IGNORECASE), 'findall', 'ignore', statuses=SAVING),
        EventParser('backup.error', re.compile(r'A previous save has not been completed', re.IGNORECASE), statuses=SAVING),
        EventParser('backup.resume', re.compile(r'Changes to the world are resumed', re.IGNORECASE), statuses=SAVING),
    ]


def parse_line(parsers: list[EventParser], line: str, status: str | None = None) -> ParsedLine | None:
    """
    Match a console line (prefix already stripped) against the parsers, first match wins.
    Parsers limited to certain statuses are skipped unless the server has one of them.
    """
    for event in parsers:
        if event.statuses is not None and status not in event.statuses:
            continue

        if event.check_type == 'findall':
            matches = event.regex.findall(line)
            if matches:
                return ParsedLine(event.name, tuple(matches), event.print_type == 'full')

        elif match := event.regex.search(line):
            return ParsedLine(event.name, match.groups(), event.print_type == 'full')

    return None
