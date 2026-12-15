# Start the panel when Windows signs in: a minimized shortcut to start.bat in the user's Startup folder.
# The browser isn't opened (--no-browser); the desktop icon still opens the panel.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\autostart.ps1          (turn on)
#        powershell -ExecutionPolicy Bypass -File scripts\autostart.ps1 -Remove  (turn off)
# Keep this file saved as UTF-8 with BOM, or PowerShell 5.1 garbles the Arabic.
param([switch]$Remove)
$root = Split-Path -Parent $PSScriptRoot
$startup = [Environment]::GetFolderPath("Startup")
$lnk = Join-Path $startup "بيت الوطن – الحجوزات.lnk"
if ($Remove) {
    if (Test-Path -LiteralPath $lnk) { Remove-Item -LiteralPath $lnk; "removed: $lnk" } else { "not set up" }
    return
}
# WScript.Shell can't save to a non-ASCII path: save under an ASCII name, then rename
$tmp = Join-Path $startup "baytwaten-sync.lnk"
$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($tmp)
$sh.TargetPath = Join-Path $root "start.bat"
$sh.Arguments = "--no-browser"
$sh.WorkingDirectory = $root
$ico = Join-Path $root "app\static\icon.ico"
if (Test-Path -LiteralPath $ico) { $sh.IconLocation = "$ico,0" }
$sh.WindowStyle = 7  # minimized
$sh.Description = "Start the baytwaten-sync panel at sign-in"
$sh.Save()
Move-Item -LiteralPath $tmp -Destination $lnk -Force
"created: $lnk"
