"""Run one explicit local capability proposal; this CLI never executes tools."""
from pathlib import Path
import argparse,json,sys
PC=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PC))
from local_assistant_extensions import LocalAssistant


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task',required=True,choices=('emotion','context','review','memory','tool','offline'))
    parser.add_argument('--input',type=Path,required=True,help='JSON object with current_user/history/robot as needed')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    payload=json.loads(args.input.read_text(encoding='utf-8-sig'))
    if not isinstance(payload,dict):raise ValueError('payload_object_required')
    tools=None
    if args.task=='tool':
        from conversation_tools import TOOLS
        names={'get_current_context','get_volume','set_volume','control_computer_music','list_reminders','create_reminder','cancel_reminder','finish'}
        tools=[t for t in TOOLS if t['function']['name'] in names]
    assistant=LocalAssistant()
    value=assistant.infer(args.task,payload,tools=tools)
    text=json.dumps({'proposal':value,'metrics':assistant.last_metrics},ensure_ascii=False,indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(text,encoding='utf-8')
    else:print(text)


if __name__=='__main__':main()
