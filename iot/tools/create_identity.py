"""Create demo identity in a private directory without printing credentials."""
import argparse,json,re,secrets
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--device-id',required=True);p.add_argument('--out',type=Path,required=True);args=p.parse_args()
if not re.fullmatch('[A-Za-z0-9_-]{1,40}',args.device_id):raise SystemExit('invalid device id')
target=args.out.resolve();repo=Path(__file__).resolve().parents[2]
if target.is_relative_to(repo):raise SystemExit('choose a private directory outside the source repository')
target.mkdir(parents=True,exist_ok=True);header=target/'demo_identity.h';record=target/'demo_identity.private.json'
if header.exists() or record.exists():raise SystemExit('identity already exists; refusing to replace a paired key')
key=secrets.token_hex(32);record.write_text(json.dumps({'device_id':args.device_id,'key':key}),encoding='utf-8')
header.write_text('#define DEMO_DEVICE_ID '+json.dumps(args.device_id)+'\n#define DEMO_DEVICE_KEY_HEX '+json.dumps(key)+'\n',encoding='utf-8')
print('Private identity files created. Keep the key private; enter it once in the local console.')
