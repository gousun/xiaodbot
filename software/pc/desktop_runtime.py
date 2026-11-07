"""Private stdio bridge for the Windows EXE; reuses the existing owned launcher.

Only bounded lifecycle events go to stdout. Child stdout/stderr stay in private
local logs; credentials and request bodies are never included in GUI events.
"""
from __future__ import annotations
import argparse,ctypes,dataclasses,http.client,json,logging,logging.handlers,os,socket,subprocess,sys,threading,time
from pathlib import Path

SERVICE='xiaod-pc-agent'
PROTOCOL='xiaod.final.service/2'


def windows_argv(command):
    if os.name!='nt':raise RuntimeError('windows_required')
    shell=ctypes.WinDLL('shell32',use_last_error=True);kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    shell.CommandLineToArgvW.argtypes=[ctypes.c_wchar_p,ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype=ctypes.POINTER(ctypes.c_wchar_p)
    kernel.LocalFree.argtypes=[ctypes.c_void_p];kernel.LocalFree.restype=ctypes.c_void_p
    count=ctypes.c_int();pointer=shell.CommandLineToArgvW(command,ctypes.byref(count))
    if not pointer:raise ValueError('invalid_command_line')
    try:return [pointer[i] for i in range(count.value)]
    finally:kernel.LocalFree(pointer)


def process_info(pid):
    if type(pid)is not int or pid<=0:return None
    shell=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    script="[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); Get-CimInstance Win32_Process -Filter 'ProcessId="+str(pid)+"' | Select-Object CommandLine,ExecutablePath | ConvertTo-Json -Compress"
    try:
        done=subprocess.run([str(shell),'-NoProfile','-NonInteractive','-Command',script],capture_output=True,timeout=5,creationflags=subprocess.CREATE_NO_WINDOW)
        return json.loads(done.stdout.decode('utf-8-sig'))
    except (OSError,ValueError,subprocess.TimeoutExpired):return None


def identity_matches(payload,project,query=process_info):
    if not isinstance(payload,dict) or payload.get('ok')is not True or payload.get('service')!=SERVICE or payload.get('protocol')!=PROTOCOL:return False
    pid=payload.get('pid')
    if type(pid)is not int or pid<=0:return False
    info=query(pid)
    if not isinstance(info,dict) or Path(info.get('ExecutablePath') or '').name.lower() not in ('python.exe','pythonw.exe'):return False
    try:
        args=windows_argv(info['CommandLine'])
        if '--serve' not in args or not any(Path(x).name.lower()=='service.py' for x in args):return False
        owner=Path(args[args.index('--project-dir')+1])
        return owner.is_absolute() and owner.resolve()==Path(project).resolve()
    except (ValueError,IndexError,KeyError,TypeError,OSError):return False


def emit(event,**data):
    print(json.dumps({'event':event,**data},ensure_ascii=False),flush=True)


def request_shutdown(project,port,expected_pid,probe):
    payload=probe('127.0.0.1',port,'/api/agent/identity')
    if payload is None:return True
    if not identity_matches(payload,project) or payload['pid']!=expected_pid:return False
    connection=http.client.HTTPConnection('127.0.0.1',port,timeout=4)
    try:
        connection.request('POST','/api/service/shutdown',body=b'{"confirm":true}',headers={
            'Content-Type':'application/json','Origin':f'http://127.0.0.1:{port}'})
        response=connection.getresponse();response.read(4096)
        return response.status in (200,202)
    except (OSError,http.client.HTTPException):return False
    finally:connection.close()


class StartupCancelled(Exception):pass


def port_open(host,port):
    try:
        with socket.create_connection((host,port),timeout=.2):return True
    except OSError:return False


def process_running(pid):
    """Read process liveness without treating an HTTP timeout as process exit."""
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[ctypes.c_uint32,ctypes.c_int,ctypes.c_uint32]
    kernel.OpenProcess.restype=ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_uint32]
    kernel.WaitForSingleObject.restype=ctypes.c_uint32
    kernel.CloseHandle.argtypes=[ctypes.c_void_p]
    handle=kernel.OpenProcess(0x100000,False,pid)
    if not handle:return False if ctypes.get_last_error()==87 else None
    try:
        state=kernel.WaitForSingleObject(handle,0)
        return True if state==258 else False if state==0 else None
    finally:kernel.CloseHandle(handle)


def service_process_exited(owned,pid):
    return owned.poll() is not None if owned is not None else process_running(pid) is False


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--project-dir',type=Path,required=True);parser.add_argument('--web-root',type=Path,required=True)
    parser.add_argument('--log-dir',type=Path,required=True);parser.add_argument('--api-port',type=int,default=8080)
    parser.add_argument('--device-port',type=int,default=8765);parser.add_argument('--check',action='store_true')
    args=parser.parse_args(argv);project=args.project_dir.resolve();web=args.web_root.resolve()
    if not (project/'service.py').is_file() or not (project/'config.json').is_file():emit('error',code='project_missing');return 2
    if not (web/'index.html').is_file():emit('error',code='web_missing');return 2
    sys.path.insert(0,str(project))
    from one_click import Launcher,default_specs,probe_http
    stop=threading.Event();parent_gone=threading.Event();cancel=threading.Event();logs=[];pumps=[];owned_pc=None;ready_pid=None;handoff=False;verified=set()
    def commands():
        for line in sys.stdin:
            if line.strip() in ('stop','cancel'):stop.set();cancel.set();return
        parent_gone.set();cancel.set()
    def probe(host,port,path):
        if cancel.is_set():raise StartupCancelled()
        result=probe_http(host,port,path,timeout=.8)
        if result is None and port_open(host,port):return {'status':'occupied_unverified'}
        if result is not None and path=='/api/agent/identity':
            pid=result.get('pid')
            if type(pid)is int and pid in verified:return result
            if not identity_matches(result,project):return {'service':'unverified_occupant'}
            verified.add(pid)
        return result
    def spawn(argv,**kwargs):
        nonlocal owned_pc
        if cancel.is_set():raise StartupCancelled()
        name='service' if any(Path(str(x)).name=='service.py' for x in argv) else 'local-model'
        args.log_dir.mkdir(parents=True,exist_ok=True)
        logger=logging.getLogger('desktop.'+name);logger.setLevel(logging.INFO);logger.propagate=False
        handler=logging.handlers.RotatingFileHandler(args.log_dir/(name+'.log'),maxBytes=2*1024*1024,backupCount=2,encoding='utf-8')
        logger.addHandler(handler);logs.append(handler)
        kwargs.update(stdout=subprocess.PIPE,stderr=subprocess.STDOUT,cwd=str(project))
        child=subprocess.Popen(argv,**kwargs)
        def pump():
            for line in iter(lambda:child.stdout.readline(4096),b''):
                logger.info(line.decode('utf-8','replace').rstrip())
            child.stdout.close()
        thread=threading.Thread(target=pump,name='desktop-'+name+'-log',daemon=True);thread.start();pumps.append(thread)
        if name=='service':owned_pc=child
        emit('progress',stage='service' if name=='service' else 'model')
        return child
    launcher=Launcher(popen=spawn,probe=probe,ready_timeout_s=90)
    try:
        emit('progress',stage='checking')
        initial=probe('127.0.0.1',args.api_port,'/api/agent/identity')
        if initial is None and port_open('127.0.0.1',args.device_port):
            emit('error',code='device_port_conflict');return 2
        specs=default_specs(str(project),python_exe=sys.executable,api_port=args.api_port,device_port=args.device_port)
        specs=[dataclasses.replace(s,argv=(*s.argv,'--web-root',str(web)),env=(*s.env,('PYTHONUTF8','1'),('PYTHONUNBUFFERED','1'),('HF_HUB_OFFLINE',os.environ.get('HF_HUB_OFFLINE','1')),('TRANSFORMERS_OFFLINE',os.environ.get('TRANSFORMERS_OFFLINE','1')))) if s.name=='pc_service' else s for s in specs]
        if args.check:
            result=launcher.check(specs)
            emit('checked',ok=result.get('ok')is True,components=[s.name for s in specs]);return 0 if result.get('ok') else 2
        threading.Thread(target=commands,name='desktop-commands',daemon=True).start()
        result=launcher.start(specs)
        if not result.get('ok'):emit('error',code=result.get('error','startup_failed'));return 2
        identity=probe('127.0.0.1',args.api_port,'/api/agent/identity')
        if not identity_matches(identity,project):emit('error',code='service_identity_failed');return 2
        ready_pid=identity['pid']
        emit('ready',pid=ready_pid,reused='pc_service' in result.get('reused',[]),components_started=result.get('started',[]))
        misses=0
        while not stop.wait(.5) and not parent_gone.is_set():
            identity=probe_http('127.0.0.1',args.api_port,'/api/agent/identity',timeout=.8)
            if identity is not None and identity.get('pid')!=ready_pid:
                handoff=True;emit('stopped',reason='service_replaced');return 0
            misses=misses+1 if identity is None else 0
            if misses>=3 and service_process_exited(owned_pc,ready_pid):
                emit('stopped',reason='service_closed');return 0
        # A tray stop explicitly stops the verified same-project service. A
        # vanished GUI only releases what this launcher itself started.
        if stop.is_set() or owned_pc is not None:
            if not request_shutdown(project,args.api_port,ready_pid,probe_http):
                handoff=True;emit('error',code='shutdown_not_confirmed');return 3
        emit('stopped',reason='user_stop' if stop.is_set() else 'launcher_closed');return 0
    except StartupCancelled:
        emit('stopped',reason='startup_cancelled');return 0
    except Exception as exc:
        emit('error',code='launcher_failed',error_type=type(exc).__name__);return 2
    finally:
        if not args.check and not handoff:
            if owned_pc is not None and owned_pc.poll() is None:
                # First allow normal service cleanup; force-stop remains scoped
                # to exactly the Popen trees owned by the existing launcher.
                if ready_pid:request_shutdown(project,args.api_port,ready_pid,probe_http)
                try:owned_pc.wait(timeout=8)
                except subprocess.TimeoutExpired:pass
            launcher.stop()
        for thread in pumps:thread.join(1)
        for log in logs:log.close()


if __name__=='__main__':raise SystemExit(main())
