"""Pinned optional test dependencies layered onto immutable SWT images offline."""

import hashlib
import io
import json
from pathlib import Path
import tarfile

import docker


PROFILES = {
    ('sympy/sympy', '1.5'): {
        'name': 'sympy-1.5-numpy',
        'python': '/opt/miniconda3/envs/testbed/bin/python',
        'requirements': ['numpy==1.23.5'],
        'wheel': 'numpy-1.23.5-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl',
        'sha256': '33161613d2269025873025b33e879825ec7b1d831317e68f4f2f0f84ed14c719',
        'reason': 'SymPy optional NumPy test profile; documented matrix lambdify example requires NumPy',
        'check': "import json,numpy as np; assert np.__version__ == '1.23.5'; assert np.eye(2).tolist() == [[1.,0.],[0.,1.]]; print(json.dumps({'numpy':np.__version__}))",
    },
}


def dependency_profile(row):
    return PROFILES.get((row['repo'], row['version']))


def profile_manifest(row):
    profile = dependency_profile(row)
    return {k: v for k, v in profile.items() if k != 'check'} if profile else None


def prepare_dependency_image(client, base, row, bench, label, publish):
    """Build only from a local official image and a SHA256-verified wheel.

    Both Agent and independent execution use the returned image ID. No package
    installation or network access occurs while evaluating submitted code.
    """
    profile = dependency_profile(row)
    if not profile:
        return base, None
    wheel = Path(bench) / 'wheels' / profile['wheel']
    if not wheel.is_file() or hashlib.sha256(wheel.read_bytes()).hexdigest() != profile['sha256']:
        raise RuntimeError('Missing or modified pinned dependency wheel: ' + str(wheel))
    key = hashlib.sha256(json.dumps({'base': base.id, 'profile': profile_manifest(row)},
                                   sort_keys=True).encode()).hexdigest()
    tag = 'cloud-code-repair/swt-deps:' + key[:24]
    folder = Path(bench) / 'dependency-images' / key
    folder.mkdir(parents=True, exist_ok=True)
    labels = {'cloud-code-repair.swt-dependency': key, 'cloud-code-repair.base-image': base.id}
    try:
        image = client.images.get(tag)
        if any((image.labels or {}).get(k) != v for k, v in labels.items()):
            raise RuntimeError('Pinned dependency image profile mismatch')
    except docker.errors.ImageNotFound:
        publish('environment', 'prepare offline dependency profile: ' + profile['name'])
        dockerfile = (
            f'FROM {base.id}\nCOPY {profile["wheel"]} /tmp/{profile["wheel"]}\n'
            f'RUN {profile["python"]} -B -m pip install --disable-pip-version-check '
            f'--no-index --no-deps /tmp/{profile["wheel"]} && rm /tmp/{profile["wheel"]}\n')
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as tar:
            blob = dockerfile.encode()
            info = tarfile.TarInfo('Dockerfile'); info.size = len(blob)
            tar.addfile(info, io.BytesIO(blob))
            tar.add(wheel, arcname=wheel.name)
        archive.seek(0)
        image, stream = client.images.build(fileobj=archive, custom_context=True, tag=tag,
            rm=True, forcerm=True, pull=False, network_mode='none', labels=labels)
        (folder / 'build.log').write_text(''.join(json.dumps(e) + '\n' for e in stream))
    container = client.containers.create(image.id, entrypoint=[], working_dir='/tmp',
        command=[profile['python'], '-B', '-c', profile['check']], network_mode='none',
        read_only=True, tmpfs={'/tmp': 'rw,size=32m'}, cap_drop=['ALL'], pids_limit=32,
        environment={'PYTHONDONTWRITEBYTECODE': '1', 'OPENBLAS_NUM_THREADS': '1'},
        labels={'cloud-code-repair.swt': label})
    try:
        container.start()
        result = container.wait(timeout=30)
        output = container.logs().decode(errors='replace')
        if result['StatusCode']:
            raise RuntimeError('Dependency import check failed: ' + output[-2000:])
    finally:
        container.remove(force=True)
    proof = {'base_image_id': base.id, 'base_repo_digests': base.attrs.get('RepoDigests'),
             'image_id': image.id, 'image_tag': tag, 'profile': profile_manifest(row),
             'network': 'none', 'wheel_sha256_verified': True, 'import_check': json.loads(output)}
    (folder / 'verification.json').write_text(json.dumps(proof, ensure_ascii=False, indent=2) + '\n')
    return image, proof
