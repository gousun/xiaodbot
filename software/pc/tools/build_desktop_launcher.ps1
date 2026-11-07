param([string]$OutputPath, [switch]$DesktopShortcut)
$ErrorActionPreference = 'Stop'
$pc = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$project = (Resolve-Path (Join-Path $pc '..\..')).Path
if (-not $OutputPath) { $OutputPath = Join-Path $project '小D控制台.exe' }
$OutputPath = [IO.Path]::GetFullPath($OutputPath)
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('spheribot-build-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($temporary) | Out-Null
try {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $web = Join-Path $pc 'web'
    $archive = Join-Path $temporary 'web.zip'
    $zip = [IO.Compression.ZipFile]::Open($archive, [IO.Compression.ZipArchiveMode]::Create)
    $assets = @(Get-ChildItem -LiteralPath $web -File -Recurse | Where-Object { $_.Extension -in '.html','.css','.js','.svg','.png','.ico','.woff2' })
    try {
        foreach ($asset in $assets) {
            $relative = $asset.FullName.Substring($web.Length + 1).Replace('\','/')
            [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,$asset.FullName,$relative,[IO.Compression.CompressionLevel]::Optimal) | Out-Null
        }
    } finally { $zip.Dispose() }
    $compiler = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    if (-not (Test-Path -LiteralPath $compiler)) { throw '缺少 Windows .NET Framework C# 编译器。' }
    $icon = Join-Path $pc 'assets\branding\xiaod-console-icon-v1.ico'
    if (-not (Test-Path -LiteralPath $icon)) { throw '缺少小D控制台图标。' }
    $arguments = @('/nologo','/target:winexe','/codepage:65001','/platform:anycpu',('/out:'+$OutputPath),
        ('/win32icon:'+$icon),
        '/r:System.Windows.Forms.dll','/r:System.Drawing.dll','/r:System.Web.Extensions.dll',
        '/r:System.IO.Compression.dll','/r:System.IO.Compression.FileSystem.dll',
        ('/resource:'+$archive+',Spheribot.Web.zip'),
        ('/resource:'+(Join-Path $pc 'desktop_runtime.py')+',Spheribot.Runtime.py'),
        ('/resource:'+$icon+',Spheribot.Icon.ico'),
        (Join-Path $pc 'desktop\Launcher.cs'))
    & $compiler @arguments
    if ($LASTEXITCODE -ne 0) { throw '启动器编译失败。' }
    if ($DesktopShortcut) {
        $shortcutPath = Join-Path ([Environment]::GetFolderPath('Desktop')) '小D控制台.lnk'
        $shell = New-Object -ComObject WScript.Shell
        if (Test-Path -LiteralPath $shortcutPath) {
            $existing = $shell.CreateShortcut($shortcutPath)
            if ($existing.TargetPath -ne $OutputPath) { throw '已有同名桌面快捷方式指向其他程序，未覆盖。' }
        }
        $shortcut = $shell.CreateShortcut($shortcutPath)
        $shortcut.TargetPath = $OutputPath
        $shortcut.WorkingDirectory = [IO.Path]::GetDirectoryName($OutputPath)
        $shortcut.Description = '启动小D服务并打开控制台'
        $shortcut.IconLocation = $icon + ',0'
        $shortcut.Save()
    }
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { $digest = [BitConverter]::ToString($hasher.ComputeHash([IO.File]::ReadAllBytes($OutputPath))).Replace('-','') }
    finally { $hasher.Dispose() }
    [pscustomobject]@{ executable=$OutputPath; bytes=(Get-Item -LiteralPath $OutputPath).Length; web_assets=$assets.Count; sha256=$digest }
} finally {
    $resolved = [IO.Path]::GetFullPath($temporary)
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if ($resolved.StartsWith($tempRoot,[StringComparison]::OrdinalIgnoreCase) -and ([IO.Path]::GetFileName($resolved)).StartsWith('spheribot-build-')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
