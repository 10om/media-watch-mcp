"""Build a source-only release from an explicit allowlist, excluding local state."""
from hashlib import sha256
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    '.gitignore', 'README.md', 'README.zh-CN.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md',
    'CHANGELOG.md', 'SECURITY.md', 'CONTRIBUTING.md', 'pyproject.toml', 'requirements.txt',
    '.github/workflows/tests.yml',
    'docs/README.md', 'docs/QUICKSTART.md', 'docs/QUICKSTART.zh-CN.md',
    'docs/SETUP.md', 'docs/SETUP.zh-CN.md', 'docs/PLATFORMS.md', 'docs/PLATFORMS.zh-CN.md',
    'docs/OPEN-SOURCES.md', 'docs/OPEN-SOURCES.zh-CN.md',
)
EXAMPLES = (
    'browser-observation-demo.json', 'collector-reddit.json', 'collector.json', 'demo.json', 'demo.vtt',
    'hermes-mcp.yaml', 'poller.json', 'reddit-demo.atom', 'open-sources.json', 'web-observations.json',
)


def main():
    if len(sys.argv) != 2:
        raise SystemExit('usage: python tools/build_release.py OUTPUT.zip')
    output = Path(sys.argv[1]).resolve()
    if output.exists():
        raise SystemExit('refusing to overwrite existing release')
    paths = [ROOT / p for p in FILES]
    paths.extend(ROOT / fn for fn in ('tools/build_release.py','tools/check_http.py'))
    paths.extend(sorted((ROOT / 'tests').glob('test_*.py')))
    paths.extend((ROOT / 'media_watch').glob('*.py'))
    paths.extend(ROOT / 'media_watch/account_ui' / name for name in ('index.html','accounts.css','accounts.js'))
    paths.extend(ROOT / 'media_watch/data_ui' / name for name in ('data.html','data.css','data.js'))
    paths.extend(ROOT / 'examples' / name for name in EXAMPLES)
    paths.extend(ROOT / 'skills/media-watch' / name for name in
                 ('SKILL.md','SKILL.zh-CN.md','README.md','references/browser-evidence.md',
                  'references/evidence.md','references/open-sources.md','references/open-sources.zh-CN.md',
                  'references/native-sources.zh-CN.md'))
    if any(not p.is_file() or p.is_symlink() for p in paths):
        raise SystemExit('missing file or symbolic link in release allowlist')
    paths.sort(key=lambda p: p.relative_to(ROOT).as_posix())
    manifest = ''.join(f'{sha256(p.read_bytes()).hexdigest()}  {p.relative_to(ROOT).as_posix()}\n' for p in paths)
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, 'x', ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, 'media-watch/' + path.relative_to(ROOT).as_posix())
        archive.writestr('media-watch/SHA256SUMS', manifest)
    output.with_suffix('.SHA256SUMS').write_bytes((f'{sha256(output.read_bytes()).hexdigest()}  {output.name}\n').encode())
    print(f'{output}: {len(paths)} files')


if __name__ == '__main__':
    main()
