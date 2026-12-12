param([string]$ProfileDirectory)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$entry = (Get-Item -LiteralPath (Join-Path $root 'portable.py')).FullName
$icon = (Get-Item -LiteralPath (Join-Path $root 'assets\icons\second-brain.ico')).FullName

# JSON escapes non-ASCII paths across Python and Windows PowerShell code pages.
$pythonJson = & py -3.14 -c 'import json, sys; print(json.dumps(sys.executable))'
if ($LASTEXITCODE -ne 0) { throw 'Python 3.14 is required.' }
$pythonDir = Split-Path -Parent ($pythonJson | ConvertFrom-Json)
$pythonw = (Get-Item -LiteralPath (Join-Path $pythonDir 'pythonw.exe')).FullName

$arguments = '"{0}" ui --open' -f $entry
if ($ProfileDirectory) {
    $directory = Get-Item -LiteralPath $ProfileDirectory
    if (!$directory.PSIsContainer) { throw 'ProfileDirectory must be a directory.' }
    # A final dot also quotes drive roots correctly (e.g. "D:\.").
    $arguments += ' --profile "{0}"' -f (Join-Path $directory.FullName '.')
}

$programs = [Environment]::GetFolderPath('Programs', 'Create')
$path = Join-Path $programs 'Второй мозг.lnk'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($path)
$link.TargetPath = $pythonw
$link.Arguments = $arguments
$link.WorkingDirectory = $root
$link.IconLocation = "$icon,0"
$link.Save()
$path
