"""Build verified SDK catalogs and create draft releases or update existing releases without changing publication state."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

SOURCE_REPO = 'x-cef/XCef'


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def write_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def matrix(config):
    rows = []
    seen = set()
    for cef in config['cef_versions']:
        if not re.fullmatch(rf"{cef['major']}\.\d+\.\d+\+g[0-9a-f]+\+chromium-{cef['major']}\.[0-9.]+", cef['version']):
            raise ValueError('Invalid or mismatched CEF version')
        for target in config['targets']:
            key = f"cef{cef['major']}-{target['platform']}-{target['architecture']}"
            if key in seen or not re.fullmatch(r'cef\d+-(windows|linux|macos)-(x64|arm64)', key):
                raise ValueError(f'Invalid/duplicate target: {key}')
            seen.add(key)
            rows.append(dict(target, cef_major=cef['major'], cef_version=cef['version'], key=key))
    if not rows:
        raise ValueError('Empty build matrix')
    return rows


def verify_source(source, tag, expected_sha=''):
    if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        raise ValueError('Source tag must be vX.Y.Z')
    sha = run('git', '-C', str(source), 'rev-parse', 'HEAD')
    if expected_sha and sha != expected_sha:
        raise ValueError('Source tag does not resolve to the dispatched commit')
    version = (Path(source) / 'VERSION').read_text(encoding='utf-8').strip()
    if tag != 'v' + version:
        raise ValueError('Source tag does not match VERSION')
    return version, sha


def source_release_notes(source, version):
    path = Path(source) / 'RELEASE_NOTES.md'
    # The initial tag predates release notes. Later tags must carry their own notes.
    if not path.exists() and version == '1.0.0':
        return ''
    if not path.is_file():
        raise ValueError('Source RELEASE_NOTES.md is required')
    sections = []
    current = None
    fence = None
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        elif re.match(r'^##\s+', line):
            current = [] if line.strip() == f'## {version}' else None
            if current is not None:
                sections.append(current)
            continue
        if current is not None:
            current.append(line)
    if len(sections) != 1:
        raise ValueError(f'Expected exactly one ## {version} section in RELEASE_NOTES.md')
    body = '\n'.join(sections[0]).strip()
    if not body:
        raise ValueError(f'Empty release notes for {version}')
    return body


def requested_matrix(config, payload):
    packages = payload.get('cef_packages', [])
    if isinstance(packages, str):
        try:
            packages = json.loads(packages)
        except json.JSONDecodeError as error:
            raise ValueError('CEF packages must be a JSON array') from error
    if not isinstance(packages, list) or len(packages) > 32 or any(not isinstance(p, str) for p in packages):
        raise ValueError('CEF packages must be an array of up to 32 filenames')
    if len(set(packages)) != len(packages):
        raise ValueError('Duplicate CEF packages')
    if not packages:
        if os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
            raise ValueError('Manual builds require at least one CEF SDK package')
        return matrix(config)
    rows = []
    for package in packages:
        match = re.fullmatch(r'cef_binary_(\d+\.\d+\.\d+\+g[0-9a-f]+\+chromium-\d+\.[0-9.]+)_([a-z0-9]+)\.tar\.bz2', package)
        if not match:
            raise ValueError('Invalid stable standard CEF SDK package filename')
        version, cef_platform = match.groups()
        targets = [target for target in config['targets'] if target['cef_platform'] == cef_platform]
        if len(targets) != 1:
            raise ValueError('Unsupported CEF package platform')
        row = matrix(dict(cef_versions=[dict(major=int(version.split('.')[0]), version=version)], targets=targets))[0]
        row.update(cef_package=package, key=f"cef{version}-{row['platform']}-{row['architecture']}")
        rows.append(row)
    return rows


def release_info(tag):
    # Pagination includes drafts visible to the repository token. API failures are fatal.
    pages = json.loads(run('gh', 'api', '--paginate', '--slurp', f"repos/{os.environ['GITHUB_REPOSITORY']}/releases?per_page=100"))
    return next((r for page in pages for r in page if r['tag_name'] == tag), None)


def release_assets(info):
    pages = json.loads(run('gh', 'api', '--paginate', '--slurp',
                          f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/{info['id']}/assets?per_page=100"))
    return {a['name']: a for page in pages for a in page}


def release_notes_body(plan):
    lines = [f"Source: [{plan['source_tag']}](https://github.com/{SOURCE_REPO}/tree/{plan['source_sha']})",
             f"Source commit: `{plan['source_sha']}`", f"Build commit: `{plan['build_sha']}`",
             '', 'Packages are uploaded independently after checksum verification.',
             'See manifest.json for the current package inventory.',
             'Build success is not a runtime compatibility certification.']
    body = '\n\n'.join(lines[:6]) + '\n' + '\n'.join(lines[6:]) + '\n'
    if plan.get('release_notes'):
        body = plan['release_notes'] + '\n\n---\n\n' + body
    return body


def prepare(args):
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    payload = event.get('client_payload', {}) if os.environ['GITHUB_EVENT_NAME'] == 'repository_dispatch' else event.get('inputs', {})
    tag = payload.get('source_tag', '')
    expected_sha = payload.get('source_sha', '')
    if os.environ['GITHUB_EVENT_NAME'] == 'repository_dispatch' and not re.fullmatch(r'[0-9a-f]{40}', expected_sha):
        raise ValueError('Dispatch requires a full source SHA')
    version, sha = verify_source(args.source, tag, expected_sha)
    rows = requested_matrix(json.loads(Path('config/builds.json').read_text()), payload)
    plan = dict(schema_version=2, source_repository=SOURCE_REPO, source_tag=tag,
                source_sha=sha, xcef_version=version,
                release_tag=tag, build_sha=os.environ['GITHUB_SHA'],
                configuration='Release', matrix=rows,
                release_notes=source_release_notes(args.source, version))
    info = release_info(tag)
    if info:
        existing_state(info, plan)
    # Fail before starting builds or creating a draft if the requested standard SDK is unavailable.
    with urllib.request.urlopen('https://cef-builds.spotifycdn.com/index.json', timeout=90) as response:
        index = json.load(response)
    for row in rows:
        versions = index[row['cef_platform']]['versions']
        if not any(v.get('channel') == 'stable' and v['cef_version'] == row['cef_version'] and any(f['type'] == 'standard' and (not row.get('cef_package') or f['name'] == row['cef_package']) for f in v['files']) for v in versions):
            raise ValueError(f"Stable standard SDK unavailable: {row['key']} {row['cef_version']}")
    if not info:
        with tempfile.TemporaryDirectory() as directory:
            notes = Path(directory) / 'notes.md'
            notes.write_text(release_notes_body(plan), encoding='utf-8')
            run('gh', 'release', 'create', plan['release_tag'], '--draft',
                '--target', plan['build_sha'], '--title', f"XCef {plan['xcef_version']}", '--notes-file', str(notes))
        plan['created_draft'] = True
    else:
        plan['created_draft'] = False
    write_json('.work/build-plan.json', plan)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
        for key, value in dict(source_sha=sha, release_tag=plan['release_tag'], matrix=json.dumps({'include': rows}), plan=json.dumps(plan)).items():
            stream.write(f'{key}={value}\n')


def sdk_filename(plan, row):
    # Match XCef scripts/build_sdk.py:create_archive exactly.
    return (f"xcef-{plan['xcef_version']}-{row['cef_version']}-"
            f"{row['platform']}-{row['architecture']}.zip")


def existing_state(info, plan, replaced_sizes=None):
    if not info:
        raise ValueError('Asset update requires an existing release')
    if info.get('immutable'):
        raise ValueError('Cannot update an immutable release')
    with tempfile.TemporaryDirectory() as directory:
        run('gh', 'release', 'download', plan['release_tag'], '--pattern', 'manifest.json', '--dir', directory)
        previous = json.loads((Path(directory) / 'manifest.json').read_text(encoding='utf-8'))
    identity = ('source_repository', 'source_tag', 'xcef_version', 'release_tag')
    if any(previous.get(key) != plan[key] for key in identity):
        raise ValueError('Release version or repository does not match the requested tag')
    remote = release_assets(info)
    replaced = replaced_sizes or {}
    seen = set()
    for asset in previous['assets']:
        name = asset['file']
        expected_size = replaced.get(name, asset['size'])
        if name in seen or name not in remote or remote[name]['size'] != expected_size:
            raise ValueError('Existing release assets do not match manifest')
        seen.add(name)
    if {sdk_filename(previous, row) for row in previous['matrix']} != seen:
        raise ValueError('Existing release matrix does not match manifest')
    # Include asset IDs and timestamps so replacing a same-size ZIP is detected too.
    snapshot = dict(release_id=info['id'], draft=info['draft'], manifest=previous,
                    assets=sorted((a['id'], a['name'], a['size'], a['updated_at']) for a in remote.values()))
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return previous, fingerprint


def write_catalog(plan, assets, directory):
    write_json(directory / 'manifest.json', dict(plan, assets=assets))
    checksums = [f"{a['sha256']}  {a['file']}" for a in assets]
    checksums.append(f"{digest(directory / 'manifest.json')}  manifest.json")
    (directory / 'SHA256SUMS').write_text('\n'.join(checksums) + '\n', encoding='utf-8')


def package_record_path(row, names):
    if row['platform'] == 'windows':
        roots = ['XCef/bin/Win64/']
    elif row['platform'] == 'linux':
        roots = ['XCef/bin/Linux/']
    else:
        architectures = ['x86_64', 'x64'] if row['architecture'] == 'x64' else ['arm64']
        roots = [f'XCef/bin/Mac/{architecture}/' for architecture in architectures]
    matches = [root for root in roots if any(name.startswith(root) for name in names)]
    if len(matches) != 1:
        raise ValueError('SDK runtime directory is missing or ambiguous')
    return matches[0] + '.package'


def check_package_record(archive, path, expected):
    entries = [entry for entry in archive.infolist() if entry.filename == path]
    if len(entries) != 1 or stat.S_ISLNK(entries[0].external_attr >> 16):
        raise ValueError('SDK .package must be a single regular file')
    if archive.read(entries[0]) != expected.encode('utf-8'):
        raise ValueError('SDK .package identity does not match package filename')


def add_package_record(package, row):
    # Append only the marker: existing compressed entries and symlink metadata stay intact.
    with zipfile.ZipFile(package, 'a') as archive:
        path = package_record_path(row, archive.namelist())
        if path not in archive.namelist():
            entry = zipfile.ZipInfo(path)
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, package.stem.encode('utf-8'))
        check_package_record(archive, path, package.stem)


def stage_package(plan, row, package_dir, output):
    packages = list(Path(package_dir).glob('*.zip'))
    if len(packages) != 1:
        raise ValueError('Expected exactly one SDK ZIP')
    package = packages[0]
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read(f"XCef/xcef-version-{row['platform']}-{row['architecture']}.json"))
    expected = dict(xcef_version=plan['xcef_version'], cef_sdk_version=row['cef_version'], platform=row['platform'], architecture=row['architecture'])
    if any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError('Packaged SDK version/target does not match build plan')
    if package.name != sdk_filename(plan, row):
        raise ValueError('SDK filename does not match XCef package naming')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    name = package.name
    shutil.copyfile(package, output / name)
    add_package_record(output / name, row)
    metadata = dict(expected, cef_major=row['cef_major'], file=name,
                    sha256=digest(output / name), size=(output / name).stat().st_size,
                    source_sha=plan['source_sha'], build_sha=plan['build_sha'])
    write_json(output / Path(name).with_suffix('.json'), metadata)


def assemble(plan, directory):
    directory = Path(directory)
    assets = []
    for row in plan['matrix']:
        name = sdk_filename(plan, row)
        item = json.loads((directory / Path(name).with_suffix('.json')).read_text())
        expected = dict(file=name, source_sha=plan['source_sha'], build_sha=plan['build_sha'],
                        xcef_version=plan['xcef_version'], cef_sdk_version=row['cef_version'],
                        cef_major=row['cef_major'], platform=row['platform'], architecture=row['architecture'])
        if any(item.get(k) != v for k, v in expected.items()):
            raise ValueError('Artifact metadata does not match build plan')
        if digest(directory / name) != item['sha256'] or (directory / name).stat().st_size != item['size']:
            raise ValueError('Artifact checksum/size mismatch')
        with zipfile.ZipFile(directory / name) as archive:
            check_package_record(archive, package_record_path(row, archive.namelist()), Path(name).stem)
        assets.append(item)
    if {p.name for p in directory.glob('*.zip')} != {a['file'] for a in assets}:
        raise ValueError('Unexpected packages')
    write_catalog(plan, assets, directory)
    return assets


def upload_package(args):
    plan = json.loads(os.environ['BUILD_PLAN'])
    row = json.loads(os.environ['BUILD_TARGET'])
    if row not in plan['matrix']:
        raise ValueError('Upload target is not in the build plan')
    single_plan = dict(plan, matrix=[row])
    assets = assemble(single_plan, args.directory)
    directory = Path(args.directory)
    zip_name = assets[0]['file']
    meta_name = Path(zip_name).with_suffix('.json').name
    run('gh', 'release', 'upload', plan['release_tag'],
        str(directory / zip_name), str(directory / meta_name), '--clobber')


def finalize(args):
    plan = json.loads(os.environ['BUILD_PLAN'])
    info = release_info(plan['release_tag'])
    if not info:
        if plan.get('created_draft'):
            return
        raise ValueError('Target release is missing')
    if info.get('immutable'):
        raise ValueError('Cannot update an immutable release')
    remote = release_assets(info)
    expected_rows = {sdk_filename(plan, row): row for row in plan['matrix']}
    meta_files = [Path(name).with_suffix('.json').name for name in expected_rows
                  if Path(name).with_suffix('.json').name in remote]
    uploaded_assets = []
    uploaded_rows = {}
    cleanup_meta_ids = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for meta_name in sorted(meta_files):
            run('gh', 'release', 'download', plan['release_tag'], '--pattern', meta_name, '--dir', str(directory))
            item = json.loads((directory / meta_name).read_text(encoding='utf-8'))
            zip_name = item.get('file')
            if zip_name not in expected_rows:
                continue
            row = expected_rows[zip_name]
            expected = dict(file=zip_name, source_sha=plan['source_sha'], build_sha=plan['build_sha'],
                            xcef_version=plan['xcef_version'], cef_sdk_version=row['cef_version'],
                            cef_major=row['cef_major'], platform=row['platform'], architecture=row['architecture'])
            if any(item.get(k) != v for k, v in expected.items()):
                continue
            if zip_name not in remote or remote[zip_name]['size'] != item['size']:
                raise ValueError(f'Uploaded release asset missing or size mismatch: {zip_name}')
            uploaded_assets.append(item)
            uploaded_rows[zip_name] = row
            cleanup_meta_ids.append(remote[meta_name]['id'])

        if not uploaded_assets:
            if plan.get('created_draft') and info.get('draft'):
                run('gh', 'release', 'delete', plan['release_tag'], '--yes')
            return

        catalog = {k: v for k, v in plan.items() if k not in ('base_fingerprint', 'created_draft')}
        if 'manifest.json' in remote:
            replaced_sizes = {a['file']: a['size'] for a in uploaded_assets}
            previous, _ = existing_state(info, plan, replaced_sizes=replaced_sizes)
            merged = {a['file']: a for a in previous['assets']}
            merged.update({a['file']: a for a in uploaded_assets})
            rows = {sdk_filename(plan, row): row for row in previous['matrix']}
            rows.update(uploaded_rows)
        else:
            merged = {a['file']: a for a in uploaded_assets}
            rows = dict(uploaded_rows)

        catalog['matrix'] = [rows[name] for name in sorted(rows)]
        write_catalog(catalog, [merged[name] for name in sorted(merged)], directory)
        write_json(directory / 'build-plan.json', catalog)
        run('gh', 'release', 'upload', plan['release_tag'], str(directory / 'build-plan.json'),
            str(directory / 'manifest.json'), str(directory / 'SHA256SUMS'), '--clobber')
        for asset_id in cleanup_meta_ids:
            run('gh', 'api', '--method', 'DELETE',
                f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/assets/{asset_id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_parser = commands.add_parser('prepare')
    prepare_parser.add_argument('--source', default='source')
    stage = commands.add_parser('stage')
    stage.add_argument('--packages', required=True)
    stage.add_argument('--output', required=True)
    upload = commands.add_parser('upload')
    upload.add_argument('--directory', required=True)
    commands.add_parser('finalize')
    args = parser.parse_args()
    if args.command == 'prepare':
        prepare(args)
    elif args.command == 'stage':
        stage_package(json.loads(os.environ['BUILD_PLAN']), json.loads(os.environ['BUILD_TARGET']), args.packages, args.output)
    elif args.command == 'upload':
        upload_package(args)
    else:
        finalize(args)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
