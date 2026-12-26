[CmdletBinding()]
param(
    [string]$SourceRoot
)

$ErrorActionPreference = 'Stop'

# Creates only the current user's desktop shortcut. It does not install
# dependencies, launch CapsWriter, register startup, or change system settings.
$sourceRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
if (-not [string]::IsNullOrWhiteSpace($SourceRoot)) {
    $sourceRoot = [System.IO.Path]::GetFullPath($SourceRoot)
}

$managerExe = [System.IO.Path]::GetFullPath((Join-Path $sourceRoot 'start_manager.exe'))
$managerScript = [System.IO.Path]::GetFullPath((Join-Path $sourceRoot 'start_manager.py'))
$pythonw = [System.IO.Path]::GetFullPath((Join-Path $sourceRoot '.venv\Scripts\pythonw.exe'))
$iconPath = [System.IO.Path]::GetFullPath((Join-Path $sourceRoot 'assets\cw-voice.ico'))
if (-not (Test-Path -LiteralPath $iconPath -PathType Leaf)) {
    throw "Project icon was not found: $iconPath"
}

$desktop = [Environment]::GetFolderPath('Desktop')
if (Test-Path -LiteralPath $managerExe -PathType Leaf) {
    # 安装版或便携打包版：直接启动同目录的冻结 exe。
    $shortcutPath = Join-Path $desktop 'CapsWriter 离线版.lnk'
    $targetPath = $managerExe
    $arguments = '--restart'
    $description = 'Start CapsWriter Offline (local voice input manager)'
    $launchHint = 'The shortcut starts the installed/portable manager executable directly.'
} else {
    # 源码版：直接用虚拟环境 pythonw 启动绝对路径的管理器脚本，不经过常驻 cmd 窗口。
    if (-not (Test-Path -LiteralPath $managerScript -PathType Leaf)) {
        throw "Manager script was not found: $managerScript"
    }
    if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
        throw "Virtual environment pythonw was not found: $pythonw. Run run.bat once to prepare the environment."
    }
    $shortcutPath = Join-Path $desktop 'CapsWriter 离线版（源码）.lnk'
    $targetPath = $pythonw
    $arguments = "`"$managerScript`" --restart"
    $description = 'Start CapsWriter Offline source (local voice input manager)'
    $launchHint = 'The shortcut starts the source version with pythonw; run.bat still prepares dependencies and models on first launch.'
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $targetPath
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $sourceRoot
$shortcut.IconLocation = "$iconPath,0"
$shortcut.Description = $description
$shortcut.Save()

Write-Host "Desktop shortcut created or updated: $shortcutPath"
Write-Host $launchHint
