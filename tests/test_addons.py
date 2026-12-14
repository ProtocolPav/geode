import json
import zipfile
from pathlib import Path

import pytest

from src.extensions.addons import MARKER, AddonError, AddonWorld

BP = '11111111-1111-1111-1111-111111111111'
RP = '22222222-2222-2222-2222-222222222222'
OTHER = '33333333-3333-3333-3333-333333333333'


def manifest(uuid, module, version=(1, 0, 0), min_engine=None, name='Pack'):
    header = {'name': name, 'uuid': uuid, 'version': list(version)}
    if min_engine:
        header['min_engine_version'] = list(min_engine)
    return json.dumps({'format_version': 2, 'header': header, 'modules': [{'type': module, 'uuid': uuid[::-1]}]})


def release(path: Path, version=(2, 0, 0), min_engine=None, bp_uuid=BP) -> Path:
    """Like amethyst-v*.zip: behaviour_pack/ and resource_pack/, plus folders that are not packs."""
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('behaviour_pack/manifest.json', manifest(bp_uuid, 'script', version, min_engine, 'Amethyst BP'))
        z.writestr('behaviour_pack/scripts/main.js', '//')
        z.writestr('resource_pack/manifest.json', manifest(RP, 'resources', version, name='Amethyst RP'))
        z.writestr('scripts-dev/package.json', '{}')
    return path


@pytest.fixture
def server(tmp_path):
    server = tmp_path / 'server'
    (server / 'worlds' / 'Everthorn').mkdir(parents=True)
    (server / 'server.properties').write_text('level-name=Everthorn\n')
    return server


def enabled(server, kind='behavior'):
    file = server / 'worlds' / 'Everthorn' / f'world_{kind}_packs.json'
    return json.loads(file.read_text()) if file.exists() else []


def test_install_into_the_world_only(server, tmp_path):
    world = AddonWorld(server)
    world.install('amethyst', '2.0.0', release(tmp_path / 'a.zip'))

    bp = server / 'worlds' / 'Everthorn' / 'behavior_packs' / 'amethyst'
    rp = server / 'worlds' / 'Everthorn' / 'resource_packs' / 'amethyst'
    assert (bp / 'scripts' / 'main.js').exists() and (rp / 'manifest.json').exists()
    assert not (server / 'behavior_packs').exists()
    assert json.loads((bp / MARKER).read_text()) == {'name': 'amethyst', 'version': '2.0.0'}
    assert enabled(server) == [{'pack_id': BP, 'version': [2, 0, 0]}]
    assert enabled(server, 'resource') == [{'pack_id': RP, 'version': [2, 0, 0]}]
    assert world.installed_version('amethyst') == '2.0.0'


def test_update_replaces_in_place_and_keeps_order(server, tmp_path):
    world = AddonWorld(server)
    (server / 'worlds' / 'Everthorn' / 'world_behavior_packs.json').write_text(json.dumps([
        {'pack_id': OTHER, 'version': [1, 0, 0]}]))
    world.install('amethyst', '1.0.0', release(tmp_path / 'a.zip', (1, 0, 0)))
    entries = enabled(server)
    entries.insert(0, entries.pop())  # the admin moved Amethyst first
    (server / 'worlds' / 'Everthorn' / 'world_behavior_packs.json').write_text(json.dumps(entries))

    (server / 'worlds' / 'Everthorn' / 'behavior_packs' / 'amethyst' / 'old.js').write_text('stale')
    world.install('amethyst', '2.0.0', release(tmp_path / 'b.zip', (2, 0, 0)))

    assert enabled(server) == [{'pack_id': BP, 'version': [2, 0, 0]}, {'pack_id': OTHER, 'version': [1, 0, 0]}]
    assert not (server / 'worlds' / 'Everthorn' / 'behavior_packs' / 'amethyst' / 'old.js').exists()
    assert world.installed_version('amethyst') == '2.0.0'


def test_remove(server, tmp_path):
    world = AddonWorld(server)
    world.install('amethyst', '2.0.0', release(tmp_path / 'a.zip'))
    world.remove('amethyst')
    assert enabled(server) == [] and enabled(server, 'resource') == []
    assert world.installed_version('amethyst') is None
    assert not (server / 'worlds' / 'Everthorn' / 'behavior_packs' / 'amethyst').exists()


def test_a_hand_installed_pack_with_the_same_id_is_refused(server, tmp_path):
    hand = server / 'behavior_packs' / 'amethyst'  # e.g. bind-mounted at the server root
    hand.mkdir(parents=True)
    (hand / 'manifest.json').write_text(manifest(BP, 'script'))
    with pytest.raises(AddonError, match='does not manage'):
        AddonWorld(server).install('amethyst', '2.0.0', release(tmp_path / 'a.zip'))
    assert enabled(server) == []


@pytest.mark.parametrize('bds, ok', [('1.26.70.3', True), ('26.70', True), ('26.60', False), ('1.26.60.1', False)])
def test_min_engine_version(server, tmp_path, bds, ok):
    archive = release(tmp_path / 'a.zip', min_engine=(1, 26, 70))
    if ok:
        AddonWorld(server).install('amethyst', '2.0.0', archive, bds)
    else:
        with pytest.raises(AddonError, match='needs Minecraft 1.26.70'):
            AddonWorld(server).install('amethyst', '2.0.0', archive, bds)


def test_mcaddon_of_mcpacks(server, tmp_path):
    bp, rp = tmp_path / 'bp.mcpack', tmp_path / 'rp.mcpack'
    with zipfile.ZipFile(bp, 'w') as z:
        z.writestr('manifest.json', manifest(BP, 'data'))
    with zipfile.ZipFile(rp, 'w') as z:
        z.writestr('manifest.json', manifest(RP, 'resources'))
    addon = tmp_path / 'thing.mcaddon'
    with zipfile.ZipFile(addon, 'w') as z:
        z.write(bp, 'bp.mcpack')
        z.write(rp, 'rp.mcpack')

    AddonWorld(server).install('thing', '1.0', addon)
    assert [e['pack_id'] for e in enabled(server)] == [BP]
    assert [e['pack_id'] for e in enabled(server, 'resource')] == [RP]


def test_release_without_packs(server, tmp_path):
    with zipfile.ZipFile(tmp_path / 'empty.zip', 'w') as z:
        z.writestr('README.md', 'nothing')
    with pytest.raises(AddonError, match='no behaviour or resource pack'):
        AddonWorld(server).install('x', '1.0', tmp_path / 'empty.zip')


def test_unmanaged(server, tmp_path):
    world = AddonWorld(server)
    world.install('amethyst', '2.0.0', release(tmp_path / 'a.zip'))
    hand = server / 'behavior_packs' / 'hand'
    hand.mkdir(parents=True)
    (hand / 'manifest.json').write_text(manifest(OTHER, 'data', name='Hand BP'))
    entries = enabled(server) + [{'pack_id': OTHER, 'version': [1, 0, 0]},
                                 {'pack_id': '44444444-4444-4444-4444-444444444444', 'version': [1, 0, 0]}]
    (server / 'worlds' / 'Everthorn' / 'world_behavior_packs.json').write_text(json.dumps(entries))

    assert world.unmanaged() == [
        {'kind': 'addon', 'name': 'Hand BP', 'version': '1.0.0', 'id': OTHER, 'location': 'behavior_packs/hand',
         'missing': False},
        {'kind': 'addon', 'name': None, 'version': None, 'id': '44444444-4444-4444-4444-444444444444',
         'location': None, 'missing': True},
    ]


@pytest.mark.parametrize('bds, ok', [('1.26.70.3', True), ('26.80', True), ('1.26.60.1', False), (None, True)])
def test_target_json_in_the_release(server, tmp_path, bds, ok):
    archive = release(tmp_path / 'a.zip')
    with zipfile.ZipFile(archive, 'a') as z:
        z.writestr('target.json', json.dumps({'minecraft': '1.26.70', 'amethyst': '2.0.0'}))
    if ok:
        AddonWorld(server).install('amethyst', '2.0.0', archive, bds)
    else:
        with pytest.raises(AddonError, match='built for BDS 1.26.70'):
            AddonWorld(server).install('amethyst', '2.0.0', archive, bds)
        assert enabled(server) == []


def test_string_manifest_versions_become_arrays_in_the_world(server, tmp_path):
    archive = tmp_path / 'a.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('behaviour_pack/manifest.json', json.dumps({
            'format_version': 2, 'header': {'name': 'BP', 'uuid': BP, 'version': '2.20.1'},
            'modules': [{'type': 'script', 'uuid': OTHER}]}))
    AddonWorld(server).install('amethyst', '2.20.1', archive)
    assert enabled(server) == [{'pack_id': BP, 'version': [2, 20, 1]}]


def test_switching_from_a_hand_install_replaces_its_world_entries(server, tmp_path):
    """Prod today: Amethyst was installed by hand and the world lists it. Its folder is removed, then Geode installs it."""
    (server / 'worlds' / 'Everthorn' / 'world_behavior_packs.json').write_text(json.dumps([
        {'pack_id': BP, 'version': [2, 18, 1]}, {'pack_id': OTHER, 'version': [1, 0, 0]}]))
    (server / 'worlds' / 'Everthorn' / 'world_resource_packs.json').write_text(json.dumps([
        {'pack_id': RP, 'version': [2, 18, 1]}]))

    AddonWorld(server).install('amethyst', '2.0.0', release(tmp_path / 'a.zip'))

    assert enabled(server) == [{'pack_id': BP, 'version': [2, 0, 0]}, {'pack_id': OTHER, 'version': [1, 0, 0]}]
    assert enabled(server, 'resource') == [{'pack_id': RP, 'version': [2, 0, 0]}]
