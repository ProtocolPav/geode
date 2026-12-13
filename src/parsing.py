import re
from dataclasses import dataclass

from src.models import EventParser


@dataclass
class ParsedLine:
    name: str
    args: tuple
    propagate: bool


def default_parsers() -> list[EventParser]:
    """
    The console lines Geode reacts to. Player events (joins, leaves, chat) belong to Amethyst,
    so Geode only parses lifecycle and backup lines.
    """
    return [
        # Server Events
        EventParser('server.start', re.compile(r'^Server started', re.IGNORECASE)),
        EventParser('server.stop', re.compile(r'^Quit correctly', re.IGNORECASE)),
        EventParser('server.stop', re.compile(r'^Exiting program', re.IGNORECASE)),
        EventParser('server.crash', re.compile(r'^Killed', re.IGNORECASE)),
        EventParser('server.crash', re.compile(r'^Crash', re.IGNORECASE)),
        EventParser('server.version', re.compile(r'^Version:?\s*(\d+\.\d+\.\d+\.\d+)$', re.IGNORECASE)),

        # Backup Events
        EventParser('backup.hold', re.compile(r'Saving', re.IGNORECASE)),
        EventParser('backup.hold.error', re.compile(r'The command is already running', re.IGNORECASE)),
        EventParser('backup.query', re.compile(r'(?:^|,\s*)([^:]+):(\d+)(?=\s*(?:,|$))', re.IGNORECASE), 'findall', 'ignore'),
        EventParser('backup.error', re.compile(r'A previous save has not been completed', re.IGNORECASE)),
        EventParser('backup.resume', re.compile(r'Changes to the world are resumed', re.IGNORECASE)),
    ]


def parse_line(parsers: list[EventParser], line: str) -> ParsedLine | None:
    """
    Match a console line (prefix already stripped) against the parsers, first match wins.
    """
    for event in parsers:
        if event.check_type == 'findall':
            matches = event.regex.findall(line)
            if matches:
                return ParsedLine(event.name, tuple(matches), event.print_type == 'full')

        elif match := event.regex.search(line):
            return ParsedLine(event.name, match.groups(), event.print_type == 'full')

    return None
