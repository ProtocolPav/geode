import os
import shutil
import tarfile
import tempfile
from pathlib import Path

import httpx
from sanic.log import logger, Colors

UNMINED_DIR = Path('../unmined/')


def copy_if_not_exists(src, dst):
    if not os.path.exists(dst):
        shutil.copy2(src, dst)


async def ensure_unmined():
    if (UNMINED_DIR / 'unmined-cli').exists():
        logger.debug('Unmined CLI already installed')
        return

    async with httpx.AsyncClient() as client:
        await install_unmined(client, UNMINED_DIR)

async def install_unmined(client: httpx.AsyncClient, unmined_dir: Path):
    data_url = "https://unmined.net/download/unmined-cli-linux-x64-dev/"
    extraction_dir = Path('../')

    with tempfile.NamedTemporaryFile(dir=extraction_dir) as file:
        logger.debug(f'Installing Unmined CLI...')

        async with client.stream('GET', data_url, headers={'User-Agent': 'Geode/1.0 (Minecraft)'}) as response:
            size_in_MB = f'{Colors.GREY}{round(int(response.headers.get("x-dlm-filesize", 0))/1000/1000, 1)}MB{Colors.END}'
            logger.info(f'{Colors.BOLD}{Colors.BLUE}Downloading Unmined CLI...{Colors.END} | {size_in_MB}')

            async for chunk in response.aiter_bytes(1024):
                file.write(chunk)

        file.flush()

        with tarfile.open(file.name, 'r:gz') as tar_file:
            root_dir = extraction_dir / Path(tar_file.getnames()[0])
            tar_file.extractall(extraction_dir)

        shutil.copytree(root_dir, unmined_dir, dirs_exist_ok=True, copy_function=copy_if_not_exists)
        shutil.rmtree(root_dir)

        logger.info(f'{Colors.BOLD}{Colors.CYAN}Unmined CLI Installed!{Colors.END} | {size_in_MB}')
