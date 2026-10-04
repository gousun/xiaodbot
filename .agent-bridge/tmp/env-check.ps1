Write-Output '=== system python ==='
$p = (Get-Command python -ErrorAction SilentlyContinue).Source
Write-Output $p
python -V 2>&1
Write-Output '=== websockets in system python? ==='
python -c "import websockets, sys; print('websockets', websockets.__version__, 'py', sys.version.split()[0])" 2>&1
Write-Output '=== laya venv python ==='
& 'F:\laya\.venv\Scripts\python.exe' -V 2>&1
Write-Output '=== laya importable from system python? ==='
python -c "import laya; print('laya OK', laya.__file__)" 2>&1 | Select-Object -First 3
Write-Output '=== pc venv? ==='
Get-ChildItem 'E:\PROJECTS\spheribot\xiaozhitemp\pc' -Force | Select-Object Name | Format-Table -AutoSize | Out-String -Width 80