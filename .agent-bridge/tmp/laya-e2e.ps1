$py = 'F:\laya\.venv\Scripts\python.exe'
$svc = 'E:\PROJECTS\spheribot\xiaozhitemp\pc\laya_service.py'
$env:HF_ENDPOINT='https://hf-mirror.com'
$env:HF_HOME='F:\laya\.hf_cache'
$env:PYTHONUTF8='1'
$logDir='E:\PROJECTS\spheribot\.agent-bridge\tmp'
$p = Start-Process -FilePath $py -ArgumentList @($svc,'--warmup') -PassThru -NoNewWindow -RedirectStandardOutput "$logDir\laya-svc.out.log" -RedirectStandardError "$logDir\laya-svc.err.log"
Write-Output "started pid=$($p.Id)"
$ok=$false
for ($i=0; $i -lt 70; $i++) { Start-Sleep -Seconds 2; try { $h = Invoke-RestMethod -Uri 'http://127.0.0.1:7861/health' -TimeoutSec 2; if ($h.ok) { $ok=$true; break } } catch {} }
Write-Output "health_ok=$ok after $($i*2)s"
if ($ok) { Write-Output ('HEALTH: ' + ($h | ConvertTo-Json -Compress)) }
$body = @{ state='你好呀，今天心情不太好'; questions=@{ mood=@{ type='choice'; instructions='这句话的情绪是什么？'; criteria=@{ happy='开心、愉快'; sad='难过、失落'; neutral='平静、没情绪' } } } } | ConvertTo-Json -Depth 8
try { $t0=Get-Date; $resp = Invoke-RestMethod -Uri 'http://127.0.0.1:7861/decide' -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 40; $ms=[math]::Round(((Get-Date)-$t0).TotalMilliseconds); Write-Output "DECIDE(${ms}ms): " ; Write-Output ($resp | ConvertTo-Json -Depth 8 -Compress) } catch { Write-Output "DECIDE FAILED: $($_.Exception.Message)" }
if ($p -and -not $p.HasExited) { taskkill /PID $p.Id /T /F | Out-Null }
Write-Output '--- svc stderr tail ---'
Get-Content "$logDir\laya-svc.err.log" -Tail 5 -ErrorAction SilentlyContinue