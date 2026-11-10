# 编译主固件。绕开 ESP-IDF 的 export.ps1：
# 该脚本会校验全部工具，缺 xtensa-esp-elf-gdb / riscv32-esp-elf / openocd / ccache
# 时整体失败，但编译本身只需要 gcc + cmake + ninja + python。
#
# 用法：
#   .\build_firmware.ps1                    增量编译到默认外置目录
#   .\build_firmware.ps1 -Menuconfig        打开图形化配置
#   .\build_firmware.ps1 -Clean             删除构建目录后全量重编
#   .\build_firmware.ps1 -BuildDir X:\b     指定构建目录
#
# 三个实践坑（都已在本脚本里规避）：
# 1. 编译阶段直接调 ninja.exe，不走 idf.py。idf.py 在 Git Bash 下会因 MSys 检测
#    直接退出。
# 2. 同一个构建目录不要并发跑两次 ninja：第二个实例会等锁，而第一个实例的子进程
#    看起来“CPU 归零、日志不涨”，很容易被误判成编译卡死。
# 3. 构建目录放在源码树外（E:\esp32\build-*）。software/firmware/build 是从别的
#    机器拷贝来的失效缓存，CMake 会以 CMakeCache 路径不一致拒绝复用它。
param(
    [string]$BuildDir = "E:\esp32\build-spheribot-main",
    [string]$SourceDir = "E:\PROJECTS\spheribot\software\firmware",
    [string]$IdfPath = "E:\esp32\idf61",
    [string]$ToolsPath = "E:\esp32\tools61\tools",
    [string]$PythonEnvRoot = "E:\esp32\tools61\python_env",
    [string]$RomElfDir = "E:\esp32\tools61\tools\esp-rom-elfs\20241011",
    [switch]$Menuconfig,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

function Get-Newest([string]$pattern) {
    $items = Get-ChildItem -Path $pattern -Directory -ErrorAction SilentlyContinue |
             Sort-Object Name -Descending
    if (-not $items) { throw "未找到工具目录: $pattern" }
    return $items[0].FullName
}

$gccBin   = Get-Newest (Join-Path $ToolsPath "xtensa-esp-elf\*\xtensa-esp-elf\bin")
$cmakeBin = Join-Path (Get-Newest (Join-Path $ToolsPath "cmake\*")) "bin"
$ninjaBin = Get-Newest (Join-Path $ToolsPath "ninja\*")
$pyRoot   = Get-Newest (Join-Path $PythonEnvRoot "idf*")
$pyExe    = Join-Path $pyRoot "Scripts\python.exe"
$ninjaExe = Get-ChildItem -Path (Join-Path $ninjaBin "ninja.exe") -ErrorAction SilentlyContinue
if (-not $ninjaExe) { throw "未找到 ninja.exe: $ninjaBin" }

$env:PATH = "$gccBin;$cmakeBin;$ninjaBin;$env:PATH"
$env:IDF_PATH = $IdfPath
$env:IDF_TOOLS_PATH = Split-Path $ToolsPath -Parent
$env:IDF_PYTHON_ENV_PATH = $pyRoot
# idf.py 从 IDF_PATH/version.txt 读版本，但 -B 全量配置路径下仍会取该环境变量；
# 缺它会报 "expected string or bytes-like object, got 'NoneType'"。
# 注意：从 zip 展开的 IDF 源码树里没有 version.txt，必须给兜底值。
$versionFile = Join-Path $IdfPath "version.txt"
if (Test-Path $versionFile) {
    $env:ESP_IDF_VERSION = (Get-Content $versionFile -Raw).Trim()
} else {
    $env:ESP_IDF_VERSION = "6.1.0"
}
$env:ESP_ROM_ELF_DIR = $RomElfDir

Write-Output "gcc   : $gccBin"
Write-Output "idf   : $env:IDF_PATH ($env:ESP_IDF_VERSION)"
Write-Output "build : $BuildDir"

if ($Clean -and (Test-Path $BuildDir)) {
    Write-Output "清理构建目录..."
    Remove-Item -Recurse -Force $BuildDir
}

Push-Location $SourceDir
try {
    $idfPy = Join-Path $IdfPath "tools\idf.py"
    if ($Menuconfig) {
        & $pyExe $idfPy -B $BuildDir menuconfig
        exit $LASTEXITCODE
    }

    if (-not (Test-Path (Join-Path $BuildDir "CMakeCache.txt"))) {
        Write-Output "首次配置..."
        & $pyExe $idfPy -B $BuildDir reconfigure
        if ($LASTEXITCODE -ne 0) { throw "配置失败" }
    }

    & $ninjaExe.FullName -C $BuildDir
    if ($LASTEXITCODE -ne 0) { throw "编译失败" }

    $bin = Join-Path $BuildDir "spheribot_bringup.bin"
    if (Test-Path $bin) {
        $size = [math]::Round((Get-Item $bin).Length / 1KB, 1)
        Write-Output "OK  $bin  ($size KB)"
    } else {
        throw "未找到 spheribot_bringup.bin"
    }
} finally {
    Pop-Location
}
