$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$repo = 'hi1245785/tune25'
$headers = @{ 'Accept'='application/vnd.github+json'; 'User-Agent'='tune25-bootstrap'; 'Cache-Control'='no-cache' }
$appDir = (Get-Location).Path
$appPath = Join-Path $appDir 'tune25.py'
$launcherPath = Join-Path $appDir 'run_tune25.bat'
$tempApp = Join-Path $env:TEMP 'tune25_bootstrap_new.py'
$tempLauncher = Join-Path $env:TEMP 'tune25_bootstrap_new.bat'
function Get-RepoText([string]$path, [string]$commit) {
  $uri = "https://api.github.com/repos/$repo/contents/$path?ref=$commit"
  $item = Invoke-RestMethod -Headers $headers -Uri $uri -TimeoutSec 30
  if (-not $item.content) { throw "GitHub returned an empty $path file" }
  $encoded = ($item.content -replace '\s', '')
  return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
}
try {
  Write-Host 'Checking the latest tune25 release...'
  $commitInfo = Invoke-RestMethod -Headers $headers -Uri "https://api.github.com/repos/$repo/commits/main" -TimeoutSec 20
  $commit = $commitInfo.sha
  if (-not $commit) { throw 'GitHub did not provide a commit ID' }
  $releaseVersion = (Get-RepoText 'VERSION' $commit).Trim()
  if ($releaseVersion -notmatch '^\d+\.\d+\.\d+$') { throw "Invalid VERSION value: $releaseVersion" }
  $source = Get-RepoText 'tune25.py' $commit
  $match = [regex]::Match($source, '(?m)^APP_VERSION\s*=\s*["'']([^"'']+)["'']')
  if (-not $match.Success) { throw 'Downloaded tune25.py has no readable APP_VERSION declaration' }
  $sourceVersion = $match.Groups[1].Value.Trim()
  if ($sourceVersion -ne $releaseVersion) { throw ('Release mismatch at commit ' + $commit + ': VERSION=' + $releaseVersion + ', app=' + $sourceVersion) }
  if ($source.Length -lt 20000) { throw 'Downloaded tune25.py is unexpectedly small' }
  $launcher = Get-RepoText 'run_tune25.bat' $commit
  if ($launcher.Length -lt 100) { throw 'Downloaded launcher is unexpectedly small' }
  [IO.File]::WriteAllText($tempApp, $source, [Text.UTF8Encoding]::new($false))
  [IO.File]::WriteAllText($tempLauncher, $launcher, [Text.Encoding]::Default)
  $localVersion = ''
  if (Test-Path $appPath) {
    $localText = [IO.File]::ReadAllText($appPath)
    $localMatch = [regex]::Match($localText, '(?m)^APP_VERSION\s*=\s*["'']([^"'']+)["'']')
    if ($localMatch.Success) { $localVersion = $localMatch.Groups[1].Value.Trim() }
  }
  if ($localVersion -ne $releaseVersion) {
    if (Test-Path $appPath) { Copy-Item -Force $appPath (Join-Path $appDir 'tune25_previous.py') }
    Move-Item -Force $tempApp $appPath
    Write-Host ('Updated tune25 from ' + $localVersion + ' to ' + $releaseVersion)
  } else {
    Remove-Item -Force $tempApp -ErrorAction SilentlyContinue
    Write-Host ('tune25 ' + $releaseVersion + ' is already installed')
  }
  if (Test-Path $launcherPath) {
    $existingLauncher = [IO.File]::ReadAllText($launcherPath)
    if ($existingLauncher -ne $launcher) {
      Copy-Item -Force $launcherPath (Join-Path $appDir 'run_tune25_previous.bat')
      Move-Item -Force $tempLauncher $launcherPath
      Write-Host 'Updated tune25 launcher'
    } else { Remove-Item -Force $tempLauncher -ErrorAction SilentlyContinue }
  } else { Move-Item -Force $tempLauncher $launcherPath }
  Write-Host ('Release verified: ' + $releaseVersion)
}
catch {
  Write-Host ('Online update check failed: ' + $_.Exception.Message)
  Write-Host 'Continuing with the existing local tune25.py.'
}
finally {
  Remove-Item -Force $tempApp, $tempLauncher -ErrorAction SilentlyContinue
}
