# 从 sdkconfig.defaults 重新生成 sdkconfig，用于从 menuconfig 漂移中恢复。
#
# 背景：software/firmware/sdkconfig 是 .gitignore 的机器本地文件，仓库里只有
# sdkconfig.defaults + sdkconfig.rtc.defaults。一旦 Kconfig 选项在 defaults 里缺项，
# 新机器构建就会缺功能甚至编译失败（例如 mbedTLS 的 DTLS-SRTP/X509 写入开关缺失，
# 会让 esp_peer 的 dtls_srtp_v6.c 以隐式声明失败）。menuconfig 里临时改的值同样
# 只存在于本地 sdkconfig，不会进 git。
#
# 用法：
#   .\reset_sdkconfig.ps1            只看会丢什么（dry-run，打印差异）
#   .\reset_sdkconfig.ps1 -Apply     真正重建
param(
    [string]$SourceDir = "E:\PROJECTS\spheribot\software\firmware",
    [string]$BuildDir = "E:\esp32\build-spheribot-main",
    [string]$IdfPath = "E:\esp32\idf61",
    [string]$ToolsPath = "E:\esp32\tools61\tools",
    [string]$PythonEnvRoot = "E:\esp32\tools61\python_env",
    [switch]$Apply
)

$ErrorActionPreference = "Stop"

$sdkconfig = Join-Path $SourceDir "sdkconfig"
if (-not (Test-Path $sdkconfig)) { throw "未找到 sdkconfig：$sdkconfig" }

function Get-ActiveSettings([string]$path) {
    $result = @{}
    foreach ($line in Get-Content $path) {
        if ($line -match '^(CONFIG_[A-Za-z0-9_]+)=(.*)$') { $result[$Matches[1]] = $Matches[2] }
        elseif ($line -match '^# (CONFIG_[A-Za-z0-9_]+) is not set$') { $result[$Matches[1]] = 'n' }
    }
    return $result
}

$current = Get-ActiveSettings $sdkconfig
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$backup = Join-Path $SourceDir "sdkconfig.bak-$stamp"

Write-Output "现有 sdkconfig 有效配置项: $($current.Count)"
Write-Output "备份路径: $backup"

if (-not $Apply) {
    Write-Output ""
    Write-Output "dry-run：删除 sdkconfig 后会回到 defaults 定义的状态。"
    Write-Output "以下非默认值只存在于本地 sdkconfig，重建后会丢失（按需搬进 sdkconfig.defaults）："
    # 无法在不重建的前提下得知 defaults 的完整取值，因此只提示需要人工确认。
    foreach ($key in @('CONFIG_ESPTOOLPY_FLASHSIZE_16MB','CONFIG_PARTITION_TABLE_CUSTOM_FILENAME',
                       'CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG','CONFIG_SPIRAM_MODE_OCT','CONFIG_BT_ENABLED',
                       'CONFIG_MBEDTLS_SSL_PROTO_DTLS','CONFIG_MBEDTLS_SSL_DTLS_SRTP',
                       'CONFIG_MBEDTLS_X509_CRT_WRITE_C','CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC',
                       'CONFIG_MBEDTLS_INTERNAL_MEM_ALLOC')) {
        if ($current.ContainsKey($key)) { Write-Output ("  {0}={1}" -f $key, $current[$key]) }
    }
    Write-Output ""
    Write-Output "确认无误后加 -Apply 执行。"
    exit 0
}

Copy-Item $sdkconfig $backup -Force
Remove-Item $sdkconfig -Force

function Get-Newest([string]$pattern) {
    $items = Get-ChildItem -Path $pattern -Directory -ErrorAction SilentlyContinue |
             Sort-Object Name -Descending
    if (-not $items) { throw "未找到: $pattern" }
    return $items[0].FullName
}
$gccBin = Get-Newest (Join-Path $ToolsPath "xtensa-esp-elf\*\xtensa-esp-elf\bin")
$pyRoot = Get-Newest (Join-Path $PythonEnvRoot "idf*")
$pyExe = Join-Path $pyRoot "Scripts\python.exe"
$env:PATH = "$gccBin;$env:PATH"
$env:IDF_PATH = $IdfPath
$env:IDF_TOOLS_PATH = Split-Path $ToolsPath -Parent
$env:IDF_PYTHON_ENV_PATH = $pyRoot
$env:ESP_IDF_VERSION = (Get-Content (Join-Path $IdfPath "version.txt") -Raw).Trim()
$env:ESP_ROM_ELF_DIR = "E:\esp32\tools61\tools\esp-rom-elfs\20241011"

Push-Location $SourceDir
try {
    & $pyExe (Join-Path $IdfPath "tools\idf.py") -B $BuildDir reconfigure
    if ($LASTEXITCODE -ne 0) { throw "reconfigure 失败，可用备份回滚：$backup" }
} finally {
    Pop-Location
}

$rebuilt = Get-ActiveSettings $sdkconfig
$lost = @($current.Keys | Where-Object { $rebuilt[$_] -ne $current[$_] })
Write-Output ""
Write-Output "重建完成。与备份相比有差异的配置项: $($lost.Count)"
foreach ($key in ($lost | Sort-Object | Select-Object -First 40)) {
    Write-Output ("  {0}: {1} -> {2}" -f $key, $current[$key], $(if ($rebuilt.ContainsKey($key)) { $rebuilt[$key] } else { '(未定义)' }))
}
Write-Output "回滚: Copy-Item '$backup' '$sdkconfig' -Force"
