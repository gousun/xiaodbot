"""把本机已登记的 IoT 设备身份导出成 demo_identity.h，供固件编译使用。

密钥只在本进程内存与目标文件之间流转，不打印到终端。
目标文件已被 .gitignore 的 **/demo_identity.h 覆盖，不会被提交。
"""
import argparse
import os
import sqlite3
import sys
from pathlib import Path

DEFAULT_DB = Path(os.environ.get('LOCALAPPDATA', '')) / 'spheribot' / 'iot' / 'devices.sqlite'
DEFAULT_OUT = Path(__file__).resolve().parents[1] / 'examples' / 'esp32s3_sender' / 'main' / 'demo_identity.h'


def main() -> int:
    ap = argparse.ArgumentParser(description='导出一台已登记设备的身份头文件')
    ap.add_argument('--device-id', required=True, help='已登记的设备 id，例如 test-s3-c577c4')
    ap.add_argument('--db', type=Path, default=DEFAULT_DB)
    ap.add_argument('--out', type=Path, default=DEFAULT_OUT)
    ap.add_argument('--force', action='store_true', help='覆盖已存在的头文件')
    args = ap.parse_args()

    if not args.db.is_file():
        print(f'找不到设备库：{args.db}', file=sys.stderr)
        return 1
    if args.out.exists() and not args.force:
        print(f'{args.out} 已存在，未覆盖；确认要替换请加 --force', file=sys.stderr)
        return 1

    con = sqlite3.connect(str(args.db))
    try:
        row = con.execute('SELECT id, name, location, secret FROM peers WHERE id=?',
                          (args.device_id,)).fetchone()
    finally:
        con.close()
    if not row:
        print(f'设备库中没有 {args.device_id}', file=sys.stderr)
        return 1
    device_id, name, location, secret = row

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        '/* 由 iot/tools/export_identity.py 生成，含配对密钥，不要提交或外传。 */\n'
        f'#define DEMO_DEVICE_ID "{device_id}"\n'
        f'#define DEMO_DEVICE_KEY_HEX "{secret}"\n',
        encoding='utf-8')
    print(f'已写出 {args.out}')
    print(f'设备 {device_id}（{location or "-"} · {name or "-"}），密钥未显示。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
