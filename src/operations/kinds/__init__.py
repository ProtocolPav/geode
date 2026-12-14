"""
One module per operation kind, each with run(op, ctx) -> result, which reads top to bottom: which lanes it takes,
in what order, and which steps it calls. The runner only queues them.
"""
from src.operations.kinds import backup

RUN = {
    'backup': backup.run,
}
