# 编译（可选烧写）IoT 发送端。绕开 export.ps1：
# 该脚本会校验全部工具，缺 xtensa-esp-elf-gdb / openocd 时整体失败，
# 但编译本身只需要 gcc + cmake + ninja。
#
# 用法：
#   .\build_iot.ps1                 增量编译
#   .\build_iot.ps1 -Flash          编译后烧写
#   .\build_iot.ps1 -Flash -Port COM11
param(
    [string]$BuildDir = "E:\esp32\build-spheribot-iot-sender",
    [string]$SourceDir = "E:\PROJECTS\spheribot\iot\examples\esp32s3_sender",
    [string]$IdfPath = "E:\esp32\idf61",
    [string]$ToolsPath = "E:\esp32\tools61\tools",
    [string]$Port = "COM11",
    [switch]$Flash
)

$ErrorActionPreference = "Stop"

function Get-Newest([string]$pattern) {
    $items = Get-ChildItem -Path $pattern -Directory -ErrorAction SilentlyContinue |
             Sort-Object Name -Descending
    if (-not $items) { throw "未找到工具目录: $pattern" }
    return $items[0].FullName
}

$gccBin = Get-Newest (Join-Path $ToolsPath "xtensa-esp-elf\*\xtensa-esp-elf\bin")
$cmakeBin = Join-Path (Get-Newest (Join-Path $ToolsPath "cmake\*")) "bin"
$ninjaBin = Get-Newest (Join-Path $ToolsPath "ninja\*")
$pyExe = Join-Path (Get-Newest "E:\esp32\tools61\python_env\idf*") "Scripts\python.exe"

$env:PATH = "$gccBin;$cmakeBin;$ninjaBin;$env:PATH"
$env:IDF_PATH = $IdfPath
$env:IDF_TOOLS_PATH = "E:\esp32\tools61"

Write-Output "gcc   : $gccBin"
Write-Output "idf   : $env:IDF_PATH"
Write-Output "build : $BuildDir"

Push-Location $SourceDir
try {
    # 首次构建时 build 目录不存在，交给 cmake 配置
    if (-not (Test-Path (Join-Path $BuildDir "CMakeCache.txt"))) {
        Write-Output "首次配置..."
        & $pyExe (Join-Path $IdfPath "tools\idf.py") -B $BuildDir reconfigure
        if ($LASTEXITCODE -ne 0) { throw "配置失败" }
    }

    ninja -C $BuildDir
    if ($LASTEXITCODE -ne 0) { throw "编译失败" }

    $bin = Join-Path $BuildDir "spheribot_iot_sender.bin"
    if (Test-Path $bin) {
        $size = [math]::Round((Get-Item $bin).Length / 1KB, 1)
        Write-Output "OK  $bin  ($size KB)"
    }

    if ($Flash) {
        Write-Output "烧写到 $Port ..."
        # esptool 会把进度和弃用提示写到 stderr；Stop 模式下会被当成终止错误。
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $pyExe -m esptool --chip esp32s3 -p $Port -b 460800 `
                write-flash --flash-mode dio --flash-freq 80m --flash-size 16MB `
                "0x0"   (Join-Path $BuildDir "bootloader\bootloader.bin") `
                "0x8000" (Join-Path $BuildDir "partition_table\partition-table.bin") `
                "0x10000" $bin 2>&1 | ForEach-Object { Write-Output $_ }
        }
        finally {
            $ErrorActionPreference = $prevEap
        }
        if ($LASTEXITCODE -ne 0) { throw "烧写失败（退出码 $LASTEXITCODE）" }
        Write-Output "烧写完成"
    }
}
finally {
    Pop-Location
}
