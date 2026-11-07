param([ValidateSet('next','previous','pause','status')][string]$Action='status')
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null=[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
    $taskMethod=[System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    } | Select-Object -First 1
    function Await-Operation($operation, [Type]$resultType) {
        $task=$taskMethod.MakeGenericMethod($resultType).Invoke($null,@($operation))
        if (-not $task.Wait(5000)) { throw 'timeout' }
        return $task.Result
    }
    $manager=Await-Operation ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
    $session=$manager.GetCurrentSession()
    if ($null -eq $session) {
        @{ok=$false;error='no_media_session'} | ConvertTo-Json -Compress
        exit 0
    }
    $info=$session.GetPlaybackInfo()
    if ($Action -eq 'status') {
        @{ok=$true;playback_status=$info.PlaybackStatus.ToString();can_pause=$info.Controls.IsPauseEnabled;can_next=$info.Controls.IsNextEnabled;can_previous=$info.Controls.IsPreviousEnabled} | ConvertTo-Json -Compress
        exit 0
    }
    if ($Action -eq 'pause' -and $info.PlaybackStatus.ToString() -eq 'Paused') {
        @{ok=$true;media_applied=$true;already_paused=$true} | ConvertTo-Json -Compress
        exit 0
    }
    $enabled=switch ($Action) {next {$info.Controls.IsNextEnabled} previous {$info.Controls.IsPreviousEnabled} pause {$info.Controls.IsPauseEnabled}}
    if (-not $enabled) {
        @{ok=$false;error='media_action_not_supported'} | ConvertTo-Json -Compress
        exit 0
    }
    $operation=switch ($Action) {next {$session.TrySkipNextAsync()} previous {$session.TrySkipPreviousAsync()} pause {$session.TryPauseAsync()}}
    $applied=Await-Operation $operation ([bool])
    @{ok=[bool]$applied;media_applied=[bool]$applied;error=$(if ($applied) {$null} else {'media_action_rejected'})} | ConvertTo-Json -Compress
} catch {
    @{ok=$false;error='windows_media_api_unavailable'} | ConvertTo-Json -Compress
}
