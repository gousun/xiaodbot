"""Merge/remove only Spheribot's two user hooks; never change notify or trust."""
from pathlib import Path
import argparse
import datetime
import json
import shutil
import subprocess
import sys

LABEL = 'Spheribot robot notification'


def install(home, *, uninstall=False, python=None, script=None):
    home = Path(home)
    path = home / 'hooks.json'
    home.mkdir(parents=True, exist_ok=True)
    original = path.read_bytes() if path.exists() else None
    document = json.loads(original.decode('utf-8-sig')) if original else {}
    hooks = document.setdefault('hooks', {})
    if not isinstance(hooks, dict):
        raise ValueError('hooks must be an object')
    command = subprocess.list2cmdline([str(python or sys.executable), '-X', 'utf8',
        str(script or Path(__file__).with_name('codex_notify_hook.py'))])
    for event in ('Stop', 'PermissionRequest'):
        groups = hooks.get(event, [])
        cleaned = []
        for group in groups:
            remaining = [h for h in group.get('hooks', []) if h.get('statusMessage') != LABEL]
            if remaining or not group.get('hooks'):
                cleaned.append({**group, 'hooks': remaining})
        if not uninstall:
            cleaned.append({'hooks': [{'type': 'command', 'command': command,
                'timeout': 5, 'statusMessage': LABEL}]})
        if cleaned:
            hooks[event] = cleaned
        else:
            hooks.pop(event, None)
    encoded = (json.dumps(document, ensure_ascii=False, indent=2)+'\n').encode('utf-8')
    if encoded != original:
        if original is not None:
            backup = path.with_name('hooks.json.spheribot-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.bak')
            shutil.copy2(path, backup)
        temporary = path.with_name('hooks.json.spheribot.tmp')
        temporary.write_bytes(encoded)
        temporary.replace(path)
    return {'installed': not uninstall, 'hooks_file': str(path), 'events': ['Stop', 'PermissionRequest'],
            'trust': 'review_required_in_codex_ui' if not uninstall else 'removed',
            'legacy_notify': 'unchanged'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--uninstall', action='store_true')
    parser.add_argument('--codex-home', type=Path, default=Path.home()/'.codex')
    args = parser.parse_args()
    print(json.dumps(install(args.codex_home, uninstall=args.uninstall), ensure_ascii=False))
