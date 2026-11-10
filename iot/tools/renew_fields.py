"""设备字段表变更后，让 PC 端重新登记同一台设备。

设备端 hello 里带的字段表只在首次登记时入库，之后新增字段会被 PC 端按
`fields.get(key) != type` 拒绝。这个脚本删掉旧档案、等设备重新 hello、
再用同一把密钥登记回去，从而把新字段表写进库。

用法（控制台服务需在运行）：
    python iot/tools/renew_fields.py --device-id test-s3-c577c4 --require humidity
脚本会提示你按一下板子的 RST；设备开机后每 15 秒发一次 hello。
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_DB = Path(os.environ.get('LOCALAPPDATA', '')) / 'spheribot' / 'iot' / 'devices.sqlite'
BACKUP_DIR = DEFAULT_DB.parent / 'renew-backup'


def backup_path(device_id: str) -> Path:
    return BACKUP_DIR / f'{device_id}.json'


def save_backup(device_id: str, profile: dict, key: str) -> Path:
    """remove 会连密钥一起删，先落一份，超时或中断后还能重跑。"""
    path = backup_path(device_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'profile': profile, 'key': key},
                               ensure_ascii=False), encoding='utf-8')
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def load_backup(device_id: str):
    path = backup_path(device_id)
    if not path.exists():
        return None, None
    data = json.loads(path.read_text(encoding='utf-8'))
    return data.get('profile'), data.get('key')


def clear_backup(device_id: str) -> None:
    try:
        backup_path(device_id).unlink()
    except OSError:
        pass


def call(base, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data,
                                 headers={'Content-Type': 'application/json'},
                                 method='GET' if payload is None else 'POST')
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        print(f'{path} 返回 {exc.code}', file=sys.stderr)
        return {'ok': False, 'error': f'http_{exc.code}'}
    except Exception as exc:                      # 端口没起或代理无后端
        print(f'{path} 不可用：{exc}', file=sys.stderr)
        return {'ok': False, 'error': 'unreachable'}


def secret_of(db: Path, device_id: str):
    con = sqlite3.connect(str(db))
    try:
        row = con.execute('SELECT secret FROM peers WHERE id=?', (device_id,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def main() -> int:
    ap = argparse.ArgumentParser(description='重新登记设备以更新字段表')
    ap.add_argument('--device-id', required=True)
    ap.add_argument('--require', default='humidity', help='新固件里新增的字段名')
    ap.add_argument('--api', default='http://127.0.0.1:8080')
    ap.add_argument('--db', type=Path, default=DEFAULT_DB)
    ap.add_argument('--timeout', type=int, default=300)
    args = ap.parse_args()

    status = call(args.api, '/api/iot/status')
    if not status.get('ok'):
        print('控制台服务未就绪，先启动服务再跑这个脚本。', file=sys.stderr)
        return 1
    devices = {d['id']: d for d in status.get('devices') or []}
    peer = devices.get(args.device_id)
    if peer and args.require in (peer.get('fields') or {}):
        print(f'{args.device_id} 已包含字段 {args.require}，无需重新登记。')
        return 0
    if peer is None and not any(p.get('id') == args.device_id for p in status.get('pending') or []) \
            and not backup_path(args.device_id).exists():
        print(f'当前既没有已登记的 {args.device_id}，也没有它的待登记 hello。', file=sys.stderr)
        return 1

    profile = None
    if peer:
        profile = {k: peer.get(k) for k in ('name', 'location', 'category')}
        key = secret_of(args.db, args.device_id)
        if not key:
            print('设备库里读不到配对密钥，无法自动登记。', file=sys.stderr)
            return 1
        saved = save_backup(args.device_id, profile, key)
        print(f'已备份档案与密钥：{saved}')
        removed = call(args.api, '/api/iot/remove', {'id': args.device_id})
        if not removed.get('ok'):
            print(f"移除旧档案失败：{removed.get('error')}", file=sys.stderr)
            return 1
        print(f'已移除旧档案：{args.device_id}')
    else:
        profile, key = load_backup(args.device_id)
        if key:
            print(f'{args.device_id} 未登记，使用上次备份的档案与密钥继续。')
        else:
            print(f'{args.device_id} 处于待登记状态，直接继续。')
            key = secret_of(args.db, args.device_id)
        if not key:
            print('设备库里没有这台设备的密钥，只能先在控制台手工登记一次。', file=sys.stderr)
            return 1

    print('请按一下板子的 RST（或在串口里发 IOT hello），等待它上报新的字段表…')
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        status = call(args.api, '/api/iot/status')
        for item in status.get('pending') or []:
            if item.get('id') != args.device_id:
                continue
            fields = item.get('fields') or {}
            if args.require not in fields:
                print(f'  收到 hello，但字段表里还没有 {args.require}，固件可能没刷成新版。')
                break
            if profile is None:
                print('  设备处于待登记状态，缺少名称/位置/类别，请在控制台手工登记。', file=sys.stderr)
                return 1
            registered = call(args.api, '/api/iot/register',
                              {'id': args.device_id, 'key': key, **profile})
            if not registered.get('ok'):
                print(f"  登记失败：{registered.get('error')}", file=sys.stderr)
                return 1
            print(f'  已登记，字段：{", ".join(sorted(fields))}')
            clear_backup(args.device_id)
            return 0
        time.sleep(3)
    print('等待超时，设备没有上报符合新字段表的 hello。', file=sys.stderr)
    if backup_path(args.device_id).exists():
        print('档案与密钥已备份，按一下板子 RST 后重跑本脚本即可接着登记。', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
