"""Codex lifecycle hook: enqueue enabled conversation events; never approve/deny."""
import json
import sys
from codex_notifications import enqueue


def main():
    try:
        raw = sys.argv[1] if len(sys.argv) == 2 else sys.stdin.read(262145)
        if len(raw) > 262144:
            return
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return
        enqueue(payload)
    except Exception:
        pass  # Notifications must never break the owner's Codex work.
    finally:
        print('{}')  # Valid no-decision output for both Stop and PermissionRequest.


if __name__ == '__main__':
    main()
