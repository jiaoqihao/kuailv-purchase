$ErrorActionPreference = 'Stop'
$package = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$base = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skills = Join-Path $base 'skills'
$name = 'kuailv-direct-purchase'
$dest = Join-Path $skills $name
$exe = Join-Path $package 'scripts\runtime\KuailvSkill.exe'
if (-not [Environment]::Is64BitOperatingSystem -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw 'Use the fully extracted Windows x64 skill package.'
}
[IO.Directory]::CreateDirectory($skills) | Out-Null
$skills = (Resolve-Path -LiteralPath $skills).Path
$dest = Join-Path $skills $name
if ($package -ne $dest) {
    if ($dest.StartsWith($package + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'CODEX_HOME must be outside the source package.' }
    $tag = [Guid]::NewGuid().ToString('N')
    $incoming = Join-Path $skills ('.' + $name + '-' + $tag)
    $robocopy = Join-Path $env:SystemRoot 'System32\robocopy.exe'
    & $robocopy $package $incoming /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP
    if ($LASTEXITCODE -ge 8) { throw "Skill copy failed. Robocopy code: $LASTEXITCODE" }
    & (Join-Path $incoming 'scripts\runtime\KuailvSkill.exe') --help | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'The staged skill runtime did not start.' }
    $backup = $null
    if (Test-Path -LiteralPath $dest) {
        $previous = Get-Item -LiteralPath $dest
        if (-not $previous.PSIsContainer -or ($previous.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'The existing skill location must be a regular directory.'
        }
        $backupRoot = Join-Path (Split-Path -Parent $skills) 'skill-backups'
        [IO.Directory]::CreateDirectory($backupRoot) | Out-Null
        $backupRoot = (Resolve-Path -LiteralPath $backupRoot).Path
        $backup = Join-Path $backupRoot ($name + '-' + $tag)
        Move-Item -LiteralPath $previous.FullName -Destination $backup
    }
    try {
        Move-Item -LiteralPath (Resolve-Path -LiteralPath $incoming).Path -Destination $dest
    } catch {
        if ($backup -and -not (Test-Path -LiteralPath $dest)) {
            Move-Item -LiteralPath $backup -Destination $dest
        }
        throw
    }
}
$resolved = (Resolve-Path -LiteralPath $dest).Path
Write-Host "Installed: $resolved"
Write-Host ('Doctor: & "' + (Join-Path $resolved 'scripts\runtime\KuailvSkill.exe') + '" doctor')
exit 0
