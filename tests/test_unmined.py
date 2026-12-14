import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.operations.steps import unmined


def test_a_cancelled_render_kills_and_waits_for_unmined(tmp_path):
    script = tmp_path / 'unmined-cli'
    script.write_text(f'#!/bin/sh\necho $$ >> {tmp_path}/pids\nexec sleep 60\n')
    script.chmod(0o755)

    async def scenario():
        with mock.patch.object(unmined, 'UNMINED', str(script)):
            task = asyncio.create_task(unmined.render_snapshot(SimpleNamespace(world=Path(tmp_path))))
            for _ in range(50):
                pids = tmp_path / 'pids'
                if pids.exists() and len(pids.read_text().split()) == len(unmined.LAYERS):
                    break
                await asyncio.sleep(0.05)
            task.cancel()
            try:
                await asyncio.wait_for(task, 5)
            except asyncio.CancelledError:
                pass
        for pid in (tmp_path / 'pids').read_text().split():
            assert not Path(f'/proc/{pid}').exists() or 'Z' in Path(f'/proc/{pid}/stat').read_text().split()[2]

    asyncio.run(scenario())


def test_a_layer_that_fails_is_reported(tmp_path):
    script = tmp_path / 'unmined-cli'
    script.write_text('#!/bin/sh\ncase "$*" in *nether*) exit 1 ;; esac\nexit 0\n')
    script.chmod(0o755)
    with mock.patch.object(unmined, 'UNMINED', str(script)):
        result = asyncio.run(unmined.render_snapshot(SimpleNamespace(world=Path(tmp_path))))
    assert result == {'completed': ['overworld', 'subway', 'the_end'], 'failed': ['nether']}
