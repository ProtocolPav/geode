import asyncio
import zipfile
from pathlib import Path
from unittest import mock

from src.handlers.backup import BackupHandler


def test_from_disk_backup_with_addons(tmp_path, monkeypatch):
    """The from-disk file list and include_addons both cover the pack folders; the backup must still succeed."""
    (tmp_path / 'geode').mkdir()
    monkeypatch.chdir(tmp_path / 'geode')

    world = tmp_path / 'server/worlds/Test'
    files = {
        'level.dat': 'level',
        'db/CURRENT': 'db',
        'behavior_packs/amethyst/manifest.json': 'behavior',
        'resource_packs/amethyst/manifest.json': 'resource',
        'world_behavior_packs.json': '[]',
    }
    for name, content in files.items():
        (world / name).parent.mkdir(parents=True, exist_ok=True)
        (world / name).write_text(content)

    uploaded = {}

    def upload(bucket, source, destination):
        with zipfile.ZipFile(source) as archive:
            uploaded.update({n: archive.read(n).decode() for n in archive.namelist() if not n.endswith('/')})

    config = {'backup': {
        'bucket_name': '', 'include_addons': True, 'include_server_files': False,
        'monthly_backups': {'enabled': False}, 'daily_backups': {'enabled': False},
        'hourly_backups': {'cloud_subdirectory': 'hourly'},
    }}
    cloud = mock.Mock(service='local')
    cloud.upload_backup.side_effect = upload

    with mock.patch('src.handlers.backup.ConfigHandler', return_value=config), \
            mock.patch('src.handlers.backup.get_cloud_service', return_value=cloud):
        path = asyncio.run(BackupHandler.from_disk('Test').backup())

    assert Path(path).parent.name == 'hourly'
    assert uploaded == {f'worlds/Test/{name}': content for name, content in files.items()}
