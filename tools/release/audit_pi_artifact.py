#!/usr/bin/env python3
"""Audit the exact Pi npm tarball with the existing package policy."""
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def main(archive: Path) -> None:
    audit = Path(__file__).with_name('audit_pi_package.js')
    with tempfile.TemporaryDirectory(prefix='titan-pi-artifact-') as directory:
        root = Path(directory)
        archived = set()
        with tarfile.open(archive, 'r:gz') as tar:
            for member in tar:
                name = PurePosixPath(member.name)
                if (not member.isfile() or not member.name.startswith('package/')
                        or '..' in name.parts or name.is_absolute()):
                    raise ValueError(f'unsafe tarball member: {member.name}')
                relative = name.relative_to('package')
                if str(relative) in archived:
                    raise ValueError(f'duplicate tarball member: {relative}')
                archived.add(str(relative))
                destination = root.joinpath(*relative.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError(f'unreadable tarball member: {member.name}')
                destination.write_bytes(source.read())
        result = subprocess.run(
            ['npm', 'pack', '--dry-run', '--json', '--ignore-scripts'],
            cwd=root, check=True, capture_output=True, text=True,
        )
        listed = {item['path'] for item in json.loads(result.stdout)[0]['files']}
        if archived != listed:
            raise ValueError(f'tarball differs from npm pack list: {sorted(archived ^ listed)}')
        subprocess.run(['node', str(audit), '--root', str(root)], check=True)


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
