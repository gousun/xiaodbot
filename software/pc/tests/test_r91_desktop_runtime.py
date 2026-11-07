import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import desktop_runtime as desktop


class DesktopRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.project=Path('E:/项目/小D/software/pc').resolve()
        self.identity={'ok':True,'service':desktop.SERVICE,'protocol':desktop.PROTOCOL,'pid':1234}
        self.info={'ExecutablePath':'C:/Python/python.exe','CommandLine':subprocess.list2cmdline([
            'C:/Python/python.exe','-X','utf8','E:/项目/小D/software/pc/service.py','--serve','--project-dir',str(self.project)])}

    def matches(self,identity=None,info=None):
        return desktop.identity_matches(self.identity if identity is None else identity,self.project,query=lambda pid:self.info if info is None else info)

    def test_unicode_quoted_command_line(self):
        values=['C:/Program Files/Python/python.exe','E:/有 空格/service.py','--project-dir','E:/有 空格/pc']
        self.assertEqual(desktop.windows_argv(subprocess.list2cmdline(values)),values)

    def test_same_project_reusable(self):
        self.assertTrue(self.matches())

    def test_other_worktree_refused(self):
        self.assertFalse(self.matches(info={**self.info,'CommandLine':self.info['CommandLine'].replace(str(self.project),'C:/different/software/pc')}))

    def test_relative_project_refused(self):
        self.assertFalse(self.matches(info={**self.info,'CommandLine':self.info['CommandLine'].replace(str(self.project),'.')}))

    def test_wrong_service_or_protocol_refused(self):
        for key in ('service','protocol','ok'):
            with self.subTest(key=key):self.assertFalse(self.matches({**self.identity,key:'other'}))

    def test_invalid_pid_refused(self):
        for pid in (True,0,-1,'1234',None):
            with self.subTest(pid=pid):self.assertFalse(self.matches({**self.identity,'pid':pid}))

    def test_unknown_executable_or_trial_refused(self):
        self.assertFalse(self.matches(info={**self.info,'ExecutablePath':'C:/unknown.exe'}))
        self.assertFalse(self.matches(info={**self.info,'CommandLine':self.info['CommandLine'].replace('service.py','trial.py')}))

    def test_uninspectable_process_refused(self):
        self.assertFalse(desktop.identity_matches(self.identity,self.project,query=lambda pid:None))

    def test_shutdown_rechecks_pid(self):
        with patch.object(desktop,'identity_matches',return_value=True),patch.object(desktop.http.client,'HTTPConnection') as connection:
            self.assertFalse(desktop.request_shutdown(self.project,8080,5678,lambda *a:self.identity))
            connection.assert_not_called()

    def test_shutdown_refuses_unknown_identity(self):
        with patch.object(desktop,'identity_matches',return_value=False),patch.object(desktop.http.client,'HTTPConnection') as connection:
            self.assertFalse(desktop.request_shutdown(self.project,8080,1234,lambda *a:self.identity))
            connection.assert_not_called()

    def test_shutdown_uses_same_origin_confirmation(self):
        with patch.object(desktop,'identity_matches',return_value=True),patch.object(desktop.http.client,'HTTPConnection') as factory:
            connection=factory.return_value;connection.getresponse.return_value.status=200
            self.assertTrue(desktop.request_shutdown(self.project,8080,1234,lambda *a:self.identity))
            request=connection.request.call_args
            self.assertEqual(request.args,('POST','/api/service/shutdown'))
            self.assertEqual(json.loads(request.kwargs['body']),{'confirm':True})
            self.assertEqual(request.kwargs['headers']['Origin'],'http://127.0.0.1:8080')
            connection.close.assert_called_once()

    def test_async_shutdown_accepted(self):
        with patch.object(desktop,'identity_matches',return_value=True),patch.object(desktop.http.client,'HTTPConnection') as factory:
            factory.return_value.getresponse.return_value.status=202
            self.assertTrue(desktop.request_shutdown(self.project,8080,1234,lambda *a:self.identity))

    def test_occupied_device_port_does_not_spawn(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ('service.py','config.json','index.html'):(root/name).touch()
            with patch('one_click.probe_http',return_value=None),patch.object(desktop,'port_open',side_effect=[False,True]),patch.object(desktop.subprocess,'Popen') as popen,patch.object(desktop,'emit') as emit:
                code=desktop.main(['--project-dir',directory,'--web-root',directory,'--log-dir',directory])
                self.assertEqual(code,2);popen.assert_not_called()
                emit.assert_any_call('error',code='device_port_conflict')


if __name__=='__main__':unittest.main()
