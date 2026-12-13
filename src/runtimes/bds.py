import os
import tempfile
import zipfile
from pathlib import Path

import httpx
from sanic.log import logger, Colors

from src.runtimes.base import ServerRuntime

VERSIONS_URL = "https://raw.githubusercontent.com/Bedrock-OSS/BDS-Versions/main/versions.json"
DATA_URL = "https://raw.githubusercontent.com/Bedrock-OSS/BDS-Versions/main/linux/{version}.json"
KEEP_FILES = ["allowlist.json", "permissions.json", "server.properties", "config/default/permissions.json"]


class BdsRuntime(ServerRuntime):
    """
    Plain Bedrock Dedicated Server, downloaded from Mojang using the Bedrock-OSS version list.
    """
    name = 'bds'

    @property
    def version_file(self) -> Path:
        return self.server_dir / 'version.geode'

    def is_installed(self) -> bool:
        return (self.server_dir / 'bedrock_server').exists()

    def version(self) -> str | None:
        return self.version_file.read_text().strip() if self.version_file.exists() else None

    def command(self) -> list[str]:
        return ['./bedrock_server']

    def message(self, raw: str) -> str:
        return '] '.join(raw.split('] ')[1:]) if raw.split('] ')[1:] else raw

    @staticmethod
    async def latest_version(client: httpx.AsyncClient) -> str:
        latest = await client.get(VERSIONS_URL)
        latest.raise_for_status()
        return latest.json()['linux']['stable']

    async def available_update(self) -> dict[str, str] | None:
        async with httpx.AsyncClient() as client:
            version = await self.latest_version(client)

        return {'minecraft': version} if version != self.version() else None

    async def prepare(self, update: bool) -> None:
        self.server_dir.mkdir(parents=True, exist_ok=True)

        if not update and self.is_installed():
            logger.info('Skipping server update check (updates.auto_update_on_start is off)')
            return

        logger.info('Checking for updates...')
        async with httpx.AsyncClient() as client:
            version = await self.latest_version(client)

            if version != self.version() or not self.is_installed():
                await self.install(version, client)

        logger.info('Server is up to date!')

    async def install(self, version: str, client: httpx.AsyncClient):
        server_data = (await client.get(DATA_URL.format(version=version))).json()

        with tempfile.TemporaryFile(dir=self.server_dir) as file:
            logger.debug(f'Found Minecraft Server version {version}')
            logger.debug(f'Found link: {server_data["download_url"]}')

            async with client.stream('GET', server_data['download_url'], headers={'User-Agent': 'Geode/1.0 (Minecraft)'}) as response:
                size_in_MB = f'{Colors.GREY}{round(server_data["size_in_bytes"]/1000/1000, 1)}MB{Colors.END}'
                logger.info(f'{Colors.BOLD}{Colors.BLUE}Downloading Bedrock Server...{Colors.END} | {size_in_MB}')

                async for chunk in response.aiter_bytes(1024):
                    file.write(chunk)

            with zipfile.ZipFile(file) as zip_file:
                zip_size = sum([x.file_size for x in zip_file.infolist()])

                size_in_MB = f'{Colors.GREY}{round(zip_size/1000/1000, 1)}MB{Colors.END}'
                logger.info(f'{Colors.BOLD}{Colors.BLUE}Installing Bedrock Server...{Colors.END} | {size_in_MB}')

                for item in zip_file.infolist():
                    if item.filename in KEEP_FILES and (self.server_dir/item.filename).exists():
                        logger.debug(f'Skipping {Colors.BOLD}{item.filename}{Colors.END}')
                    else:
                        zip_file.extract(item.filename, self.server_dir)

            for i in self.server_dir.iterdir():
                os.chmod(i, 0o755)

            self.version_file.write_text(version)
            logger.info(f'{Colors.BOLD}{Colors.CYAN}Server Version {version} Installed!{Colors.END} | {size_in_MB}')
