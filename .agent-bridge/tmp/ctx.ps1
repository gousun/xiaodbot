$logs = @('0003-project-recon-v2','0004-action-model','0005-memory-store')
foreach ($n in $logs) {
  $p = "E:\PROJECTS\spheribot\.agent-bridge\logs\$n.json"
  $rec = Get-Content $p -Raw | ConvertFrom-Json
  $cu = [regex]::Match($rec.stdout, '"contextUsed":\s*(\d+)').Groups[1].Value
  $tt = [regex]::Match($rec.stdout, '"totalTokens":\s*(\d+)').Groups[1].Value
  Write-Output "$n contextUsed=$cu totalTokens=$tt durMin=$([math]::Round($rec.durationMs/60000,1))"
}