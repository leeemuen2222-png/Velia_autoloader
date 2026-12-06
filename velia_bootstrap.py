"""Velia startup dependency bootstrap (stdlib-only; run with the player's Python).

Install only missing modules. Installation uses sys.executable, so GPU/Qt
libraries cannot accidentally land in another Python installation.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass

ROOT = Path(__file__).resolve().parent
LOG = ROOT / 'logs' / 'velia_dependencies.log'
STATE = ROOT / 'local' / 'preferences' / 'velia_bootstrap_state.json'
RETRY_AFTER_SECONDS = 24 * 60 * 60

@dataclass(frozen=True)
class Dependency:
    module: str
    distribution: str
    group: str
    critical: bool = False

# Qt app and music formats; Pillow/NumPy are used by Spine frame generation.
# GPU packages are required for *GPU* Ragdoll, but not for starting the player.
# Optional extras accelerate CPU rendering or add bundled ffmpeg support.
DEPENDENCIES = (
    Dependency('PySide6.QtWidgets', 'PySide6', 'Player', True),
    Dependency('mutagen', 'mutagen', 'Player', True),
    Dependency('PIL', 'Pillow', 'Spine', True),
    Dependency('numpy', 'numpy', 'Spine/GPU', True),
    Dependency('moderngl', 'moderngl', 'GPU'),
    Dependency('glcontext', 'glcontext', 'GPU'),
    Dependency('imageio_ffmpeg', 'imageio-ffmpeg', 'Music export'),
    Dependency('cv2', 'opencv-python-headless', 'Optional CPU acceleration'),
    Dependency('numba', 'numba', 'Optional CPU acceleration'),
)


def record(message: str) -> None:
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {message}'
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open('a', encoding='utf-8') as output:
            output.write(line + '\n')
    except OSError:
        pass


def available(module: str) -> bool:
    try:
        importlib.import_module(module)
        return True
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def load_failures() -> dict:
    try:
        data = json.loads(STATE.read_text(encoding='utf-8'))
        # Do not persist failures across interpreter changes.
        if data.get('python') == sys.executable:
            return dict(data.get('failures', {}))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}


def save_failures(failures: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({'python': sys.executable, 'failures': failures}, indent=2), encoding='utf-8')
    except OSError as exc:
        record(f'Warning: could not persist dependency state: {exc}')


def invoke_pip(dist: str) -> tuple[bool, str]:
    command = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
               '--no-input', '--prefer-binary', '--retries', '1', '--timeout', '12', dist]
    record(f'Installing {dist} with {sys.executable}')
    try:
        result = subprocess.run(command, cwd=str(ROOT), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors='replace',
                                timeout=240, check=False)
        output = (result.stdout or '')[-5000:]
        if result.returncode == 0:
            record(f'pip completed for {dist}')
            return True, output
        record(f'pip failed for {dist} (exit {result.returncode}): {output[-900:]}')
        return False, output
    except (OSError, subprocess.TimeoutExpired) as exc:
        record(f'pip exception for {dist}: {exc}')
        return False, str(exc)


def ensure_pip() -> bool:
    if available('pip'):
        return True
    record('pip missing; attempting Python ensurepip')
    try:
        result = subprocess.run([sys.executable, '-m', 'ensurepip', '--upgrade'],
                                capture_output=True, text=True, timeout=120)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        record(f'ensurepip failed: {exc}')
        return False


def bootstrap(repair: bool = False) -> int:
    record(f'Velia dependency check: Python {sys.version.split()[0]} at {sys.executable}')
    missing = [dep for dep in DEPENDENCIES if not available(dep.module)]
    if not missing:
        record('All prerequisites are available; no installation needed')
        return 0
    record('Missing: ' + ', '.join(dep.distribution for dep in missing))
    if not ensure_pip():
        record('ERROR: pip is unavailable; unable to install missing dependencies')
        return 1 if any(dep.critical for dep in missing) else 0
    failures = load_failures()
    now = time.time()
    critical_missing = []
    optional_missing = []
    for dep in missing:
        previous = failures.get(dep.distribution)
        if not dep.critical and not repair and isinstance(previous, (int, float)) and now - previous < RETRY_AFTER_SECONDS:
            record(f'Skipping {dep.distribution}; failed recently. Use run.bat repair to retry now.')
            optional_missing.append(dep.distribution)
            continue
        ok, _output = invoke_pip(dep.distribution)
        importlib.invalidate_caches()
        if ok and available(dep.module):
            failures.pop(dep.distribution, None)
            record(f'Available: {dep.distribution}')
        else:
            failures[dep.distribution] = time.time()
            (critical_missing if dep.critical else optional_missing).append(dep.distribution)
            record(f'{"REQUIRED" if dep.critical else "OPTIONAL"} dependency unavailable: {dep.distribution}')
    save_failures(failures)
    if critical_missing:
        record('ERROR: required dependencies missing: ' + ', '.join(critical_missing))
        record('Check internet/proxy permissions, then run: run.bat repair')
        return 1
    if optional_missing:
        record('Player will launch; unavailable optional features: ' + ', '.join(optional_missing))
        if any(name in optional_missing for name in ('moderngl', 'glcontext')):
            record('GPU Ragdoll unavailable; CPU fallback will be used until GPU dependencies install')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Install Velia prerequisites into the selected Python environment')
    parser.add_argument('--repair', action='store_true', help='Retry failed optional installs immediately')
    options = parser.parse_args()
    try:
        raise SystemExit(bootstrap(repair=options.repair))
    except Exception:
        record('Unexpected dependency bootstrap error:\n' + traceback.format_exc())
        raise SystemExit(1)
