$ErrorActionPreference = 'Stop'
$package = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$base = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$dest = Join-Path $base 'skills\kuailv-direct-purchase'
$exe = Join-Path $package 'scripts\runtime\KuailvSkill.exe'
if (-not [Environment]::Is64BitOperatingSystem -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw 'Use the fully extracted Windows x64 skill package.'
}
[IO.Directory]::CreateDirectory($dest) | Out-Null
$resolved = (Resolve-Path -LiteralPath $dest).Path
if ($package -ne $resolved) {
    if ($resolved.StartsWith($package + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'CODEX_HOME must be outside the extracted source package.'
    }
    $robocopy = Join-Path $env:SystemRoot 'System32\robocopy.exe'
    & $robocopy $package $resolved /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP
    if ($LASTEXITCODE -ge 8) { throw "Skill copy failed. Robocopy code: $LASTEXITCODE" }
}
Write-Host "Installed: $resolved"
Write-Host ('Doctor: & "' + (Join-Path $resolved 'scripts\runtime\KuailvSkill.exe') + '" doctor')
exit 0
