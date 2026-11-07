"""Shared action inputs and an optional cloud planner; host fences stay intact."""
import json


def build_messages(pipeline, user_text):
    from model_action_control import PROMPT, context, planning_examples
    with pipeline._history_lock:
        recent=[{'role':m.get('role'),'content':str(m.get('content') or '')[:320]}
                for m in list(pipeline._history)[-8:]]
    actual_context='上面的问答仅是格式示例，不是实际历史。以下才是本轮真实逻辑姿态与最近对话数据，省略指代从这里理解，本轮用户原话最高优先。\n'+json.dumps(
        {'robot':context(pipeline._device_link),'recent_dialogue':recent},ensure_ascii=False)
    return [{'role':'system','content':PROMPT}, *planning_examples(),
            {'role':'user','content':actual_context+'\n[本轮用户原话]\n'+user_text[:1200]}]


def cloud_action(pipeline, user_text, cancel_event):
    if cancel_event.is_set():
        raise InterruptedError('cancelled')
    from openai import APITimeoutError, APIConnectionError, APIStatusError
    try:
        response=pipeline._cloud().with_options(timeout=10.0,max_retries=0).chat.completions.create(
            model=pipeline.action_model_name, messages=build_messages(pipeline,user_text),
            temperature=0.0,max_tokens=384,response_format={'type':'json_object'},
            extra_body={'thinking':{'type':'disabled'}})
    except APITimeoutError:
        raise TimeoutError('local_action_timeout') from None
    except APIStatusError:
        raise RuntimeError('local_action_http_error') from None
    except APIConnectionError:
        raise RuntimeError('local_action_unavailable') from None
    if cancel_event.is_set():
        raise InterruptedError('cancelled')
    choices=getattr(response,'choices',None) or []
    if not choices:
        raise RuntimeError('local_action_schema_invalid')
    choice=choices[0]
    if choice.finish_reason=='length':
        raise RuntimeError('local_action_output_truncated')
    if choice.finish_reason!='stop':
        raise RuntimeError('local_action_output_incomplete')
    try:
        parsed=json.loads(choice.message.content)
    except (ValueError,TypeError):
        raise RuntimeError('local_action_malformed_json') from None
    if not isinstance(parsed,dict) or set(parsed)!={'action'}:
        raise RuntimeError('local_action_schema_invalid')
    try:
        return pipeline._expand_compact_action(parsed['action'])
    except (OverflowError,TypeError,ValueError,KeyError):
        raise RuntimeError('local_action_schema_invalid') from None
