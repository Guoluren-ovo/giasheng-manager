# 在桌面创建「伽声管家」快捷方式
$ErrorActionPreference = "Stop"
$proj = "D:\伽声耳机管理"
$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "伽声管家.lnk"
$sc = $shell.CreateShortcut($lnkPath)
$sc.TargetPath = Join-Path $proj "run.bat"
$sc.WorkingDirectory = $proj
$sc.WindowStyle = 1
$sc.Description = "伽声管家 - 伽声耳机管理助手"
$icon = Join-Path $proj "assets\icon.ico"
if (Test-Path $icon) { $sc.IconLocation = "$icon,0" }
$sc.Save()
Write-Output "shortcut created: $lnkPath"