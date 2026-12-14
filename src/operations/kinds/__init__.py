"""
One module per operation kind, each with run(op, ctx) -> result, which reads top to bottom: which lanes it takes,
in what order, and which steps it calls. The runner only queues them.
"""
from src.operations.kinds import backup, lifecycle, map_render, restore, update

RUN = {
    'backup': backup.run,
    'map_render': map_render.run,
    'start': lifecycle.start,
    'stop': lifecycle.stop,
    'restart': lifecycle.restart,
    'restore': restore.run,
    'update': update.run,
}
