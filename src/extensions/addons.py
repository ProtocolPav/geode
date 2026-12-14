"""
Addons (behaviour and resource packs) installed into one world: worlds/<level>/behavior_packs/ and resource_packs/,
enabled in the world's world_behavior_packs.json / world_resource_packs.json. Never at the server root, so one
world's addons do not apply to every world on the server.

Each pack folder Geode installs carries a marker file naming the extension and release version. Packs without
one were put there by hand: Geode lists them but never changes them. The markers live in the world folder, so
backups and restores carry them with the packs.
"""
import json
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from jproperties import Properties

from src.runtimes.endstone import minecraft_key

MARKER = '.geode-extension.json'
PACK_TYPES = {'behavior': 'behavior_packs', 'resource': 'resource_packs'}
WORLD_FILES = {'behavior': 'world_behavior_packs.json', 'resource': 'world_resource_packs.json'}


class AddonError(Exception):
    pass


@dataclass
class Pack:
    path: Path
    type: str  # behavior | resource
    uuid: str
    name: str
    version: object  # As in the manifest: [1, 2, 3] or "1.2.3"
    min_engine_version: object | None = None
    marker: dict | None = None


def level_name(server_dir: Path) -> str:
    properties = Properties()
    with open(server_dir / 'server.properties', 'rb') as file:
        properties.load(file)
    return properties.properties['level-name']


def read_json(path: Path):
    text = path.read_text(encoding='utf-8-sig')
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Some packs ship manifests with // comments
        return json.loads(re.sub(r'^\s*//.*$', '', text, flags=re.MULTILINE))


def read_pack(path: Path) -> Pack | None:
    manifest_file = path / 'manifest.json'
    if not manifest_file.is_file():
        return None
    try:
        manifest = read_json(manifest_file)
        header = manifest['header']
    except (ValueError, KeyError, TypeError):
        return None

    module_types = {module.get('type') for module in manifest.get('modules', [])}
    if 'resources' in module_types:
        pack_type = 'resource'
    elif module_types & {'data', 'script', 'javascript'}:
        pack_type = 'behavior'
    else:
        return None  # skin packs, world templates

    marker_file = path / MARKER
    marker = read_json(marker_file) if marker_file.is_file() else None
    return Pack(path, pack_type, header['uuid'], header.get('name', path.name), header.get('version'),
                header.get('min_engine_version'), marker)


def find_packs(root: Path) -> list[Pack]:
    """Packs in an extracted release: every folder with a manifest.json, and .mcpack files inside .mcaddon files."""
    for nested in list(root.rglob('*.mcpack')):
        target = nested.with_suffix('')
        with zipfile.ZipFile(nested) as archive:
            archive.extractall(target)

    packs = []
    for manifest in sorted(root.rglob('manifest.json')):
        if any(manifest.is_relative_to(p.path) for p in packs):
            continue  # a nested manifest belongs to the pack above it
        pack = read_pack(manifest.parent)
        if pack:
            packs.append(pack)
    return packs


def version_key(version) -> tuple[int, ...]:
    if isinstance(version, str):
        version = re.findall(r'\d+', version)
    return tuple(int(v) for v in version or [])


def world_version(version):
    """world_*_packs.json lists versions as [major, minor, patch]; newer manifests may write "major.minor.patch"."""
    if isinstance(version, str) and re.fullmatch(r'\d+\.\d+\.\d+', version):
        return [int(part) for part in version.split('.')]
    return version


class AddonWorld:
    def __init__(self, server_dir: Path, level: str | None = None):
        self.server_dir = server_dir
        self.level = level or level_name(server_dir)
        self.world_dir = server_dir / 'worlds' / self.level

    def pack_dir(self, pack_type: str) -> Path:
        return self.world_dir / PACK_TYPES[pack_type]

    def world_packs(self) -> list[Pack]:
        packs = []
        for pack_type in PACK_TYPES:
            folder = self.pack_dir(pack_type)
            if folder.is_dir():
                packs += [p for p in (read_pack(d) for d in sorted(folder.iterdir()) if d.is_dir()) if p]
        return packs

    def root_packs(self) -> list[Pack]:
        packs = []
        for folder_name in PACK_TYPES.values():
            folder = self.server_dir / folder_name
            if folder.is_dir():
                packs += [p for p in (read_pack(d) for d in sorted(folder.iterdir()) if d.is_dir()) if p]
        return packs

    def managed(self, name: str) -> list[Pack]:
        return [p for p in self.world_packs() if p.marker and p.marker.get('name') == name]

    def installed_version(self, name: str) -> str | None:
        packs = self.managed(name)
        return packs[0].marker.get('version') if packs else None

    def enabled(self, pack_type: str) -> list[dict]:
        file = self.world_dir / WORLD_FILES[pack_type]
        return read_json(file) if file.is_file() else []

    def _write_enabled(self, pack_type: str, entries: list[dict]):
        file = self.world_dir / WORLD_FILES[pack_type]
        file.write_text(json.dumps(entries, indent=2) + '\n')

    def install(self, name: str, version: str, archive: Path, bds_version: str | None = None) -> list[Pack]:
        """
        Install or replace the addon `name` from a release zip (.zip, .mcaddon or .mcpack). Nothing in the world
        changes until the release has been read and checked.
        """
        if not self.world_dir.is_dir():
            raise AddonError(f'World {self.level} does not exist yet; start the server once to create it')

        with tempfile.TemporaryDirectory(dir=self.world_dir.parent) as temp:
            extracted = Path(temp) / 'release'
            with zipfile.ZipFile(archive) as zip_file:
                zip_file.extractall(extracted)

            packs = find_packs(extracted)
            if not packs:
                raise AddonError(f'{name} {version} contains no behaviour or resource pack')
            self._check_target(name, version, extracted / 'target.json', bds_version)
            self._check(name, version, packs, bds_version)

            old = self.managed(name)
            for pack in old:
                shutil.rmtree(pack.path)  # their world_*_packs.json entries are replaced in place below

            installed = []
            for pack_type in PACK_TYPES:
                of_type = [p for p in packs if p.type == pack_type]
                for index, pack in enumerate(of_type):
                    folder = self.pack_dir(pack_type) / (name if index == 0 else f'{name}-{index + 1}')
                    folder.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(pack.path, folder)
                    (folder / MARKER).write_text(json.dumps({'name': name, 'version': version}) + '\n')
                    installed.append(read_pack(folder))

            for pack_type in PACK_TYPES:
                # Also replaces entries a hand install left for the same packs, e.g. when switching to a managed addon
                self._enable(pack_type, [p for p in installed if p.type == pack_type],
                             [p.uuid for p in old] + [p.uuid for p in installed])

        return installed

    @staticmethod
    def _check_target(name: str, version: str, target_file: Path, bds_version: str | None):
        """A release may name the oldest BDS it runs on in a target.json at its root (Amethyst does)."""
        if not bds_version or not target_file.is_file():
            return
        target = read_json(target_file).get('minecraft')
        if target and minecraft_key(target) > minecraft_key(bds_version):
            raise AddonError(f'{name} {version} is built for BDS {target}, and the server runs {bds_version}')

    def _check(self, name: str, version: str, packs: list[Pack], bds_version: str | None):
        if bds_version:
            for pack in packs:
                needs = '.'.join(map(str, version_key(pack.min_engine_version)))
                if pack.min_engine_version and minecraft_key(needs) > minecraft_key(bds_version):
                    raise AddonError(f'{name} {version}: {pack.name} needs Minecraft {needs} or newer, '
                                     f'and the server runs {bds_version}')

        own = {p.uuid for p in self.managed(name)}
        others = [p for p in self.world_packs() + self.root_packs() if p.uuid not in own and not (p.marker and p.marker.get('name') == name)]
        for pack in packs:
            clash = next((o for o in others if o.uuid == pack.uuid), None)
            if clash:
                raise AddonError(
                    f'{name} {version}: pack {pack.name} ({pack.uuid}) is already installed at {clash.path}, which Geode '
                    f'does not manage. Remove it first, so the world does not load two packs with the same ID.')

    def _enable(self, pack_type: str, packs: list[Pack], replaced: list[str]):
        if not packs and not any(e.get('pack_id') in replaced for e in self.enabled(pack_type)):
            return
        entries = self.enabled(pack_type)
        position = next((i for i, e in enumerate(entries) if e.get('pack_id') in replaced), len(entries))
        entries = [e for e in entries if e.get('pack_id') not in replaced]
        position = min(position, len(entries))
        new = [{'pack_id': p.uuid, 'version': world_version(p.version)} for p in packs]
        entries[position:position] = new
        self._write_enabled(pack_type, entries)

    def remove(self, name: str):
        packs = self.managed(name)
        for pack_type in PACK_TYPES:
            uuids = {p.uuid for p in packs}
            entries = self.enabled(pack_type)
            kept = [e for e in entries if e.get('pack_id') not in uuids]
            if len(kept) != len(entries):
                self._write_enabled(pack_type, kept)
        for pack in packs:
            shutil.rmtree(pack.path)

    def unmanaged(self) -> list[dict]:
        """Packs the world enables that Geode did not install, wherever they are."""
        world = {p.uuid: p for p in self.world_packs()}
        root = {p.uuid: p for p in self.root_packs()}
        result = []
        for pack_type in PACK_TYPES:
            for entry in self.enabled(pack_type):
                pack = world.get(entry.get('pack_id')) or root.get(entry.get('pack_id'))
                if pack and pack.marker:
                    continue
                result.append({
                    'kind': 'addon',
                    'name': pack.name if pack else None,
                    'version': '.'.join(map(str, version_key(pack.version))) if pack else None,
                    'id': entry.get('pack_id'),
                    'location': str(pack.path.relative_to(self.server_dir)) if pack else None,
                    'missing': pack is None,
                })
        return result
