$env:PYTHONUTF8='1'
$pc='E:\PROJECTS\spheribot\xiaozhitemp\pc'
$tmp='E:\PROJECTS\spheribot\.agent-bridge\tmp'
$p = Start-Process python -ArgumentList 'run_robot.py','--no-browser','--port','8099' -WorkingDirectory $pc -PassThru -NoNewWindow -RedirectStandardOutput "$tmp\robot.out.log" -RedirectStandardError "$tmp\robot.err.log"
Write-Output "robot pid=$($p.Id)"
$ok=$false
for ($i=0; $i -lt 90; $i++) {
  Start-Sleep -Seconds 2
  try { $s = Invoke-RestMethod -Uri 'http://127.0.0.1:8099/api/state' -TimeoutSec 3; if ($s.ok) { $ok=$true; break } } catch {}
}
Write-Output "state_ok=$ok after $($i*2)s"
if ($ok) { Write-Output ('STATE: ' + ($s | ConvertTo-Json -Compress -Depth 6)) }
try { $h = Invoke-WebRequest -Uri 'http://127.0.0.1:8099/' -TimeoutSec 5; Write-Output "index_html_status=$($h.StatusCode) len=$($h.Content.Length) has240=$($h.Content -match '240')" } catch { Write-Output "root failed: $($_.Exception.Message)" }
try { $b = Invoke-RestMethod -Uri 'http://127.0.0.1:8099/api/action/builtins' -TimeoutSec 5; Write-Output ('builtins_keys: ' + (($b | Get-Member -MemberType NoteProperty | Select-Object -ExpandProperty Name) -join ',')) } catch { Write-Output 'builtins failed' }
if ($p -and -not $p.HasExited) { taskkill /PID $p.Id /T /F | Out-Null }
Start-Sleep -Seconds 2
Write-Output '--- robot.out tail ---'; Get-Content "$tmp\robot.out.log" -Tail 12 -ErrorAction SilentlyContinue
Write-Output '--- robot.err tail ---'; Get-Content "$tmp\robot.err.log" -Tail 6 -ErrorAction SilentlyContinue
Write-Output '--- leftover ports ---'; (Get-NetTCPConnection -State Listen -LocalPort 8099,7861 -ErrorAction SilentlyContinue | Measure-Object).Count