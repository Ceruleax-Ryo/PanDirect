"""Build the CLI and agent skill from a single copy of pandirect.py."""
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    'pandirect-cli.zip': {
        'pandirect.py': 'pandirect.py',
        'README.md': 'README.md',
        'LICENSE': 'LICENSE',
    },
    'pandirect-skill.zip': {
        'pandirect/SKILL.md': 'skill/pandirect/SKILL.md',
        'pandirect/scripts/pandirect.py': 'pandirect.py',
        'pandirect/LICENSE': 'LICENSE',
    },
}


def build(directory):
    directory.mkdir(exist_ok=True, parents=True)
    sums = []
    for name, entries in PACKAGES.items():
        path = directory / name
        with ZipFile(path, 'w', compression=ZIP_DEFLATED) as archive:
            for target, source in entries.items():
                archive.write(ROOT / source, target)
        sums.append(f'{sha256(path.read_bytes()).hexdigest()}  {name}\n')
        print(path)
    checksums = directory / 'SHA256SUMS.txt'
    checksums.write_bytes(''.join(sums).encode('ascii'))
    print(checksums)


if __name__ == '__main__':
    build(ROOT / 'dist')
