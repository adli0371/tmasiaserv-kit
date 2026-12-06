# Safe 1-command updater for tmasiaserv-kit (Windows PowerShell).
# Downloads the latest GitHub Release zip, REQUIRES SHA256SUMS.txt verification by default
# (pass -AllowUnverified to opt out explicitly), safely extracts rejecting path traversal,
# updates agent/*.py and modes/*.Script.txt, and NEVER touches agent.json or data folders.
param(
  [string]$Repo = "adli0371/tmasiaserv-kit",
  [switch]$AllowUnverified
)
$ErrorActionPreference = "Stop"
try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
} catch {
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
}

$KitDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("tmasiaserv-update-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null

function Install-Atomic([string]$Source, [string]$Dest) {
  $Dir = Split-Path -Parent $Dest
  if (-not (Test-Path $Dir)) { New-Item -ItemType Directory -Force -Path $Dir | Out-Null }
  $Stage = "$Dest.new"
  Copy-Item -LiteralPath $Source -Destination $Stage -Force
  Move-Item -LiteralPath $Stage -Destination $Dest -Force
}

try {
  $ZipPath = Join-Path $TmpDir "tmasiaserv-kit.zip"
  $SumPath = Join-Path $TmpDir "SHA256SUMS.txt"
  Write-Host "Downloading latest tmasiaserv-kit from $Repo..."
  Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$Repo/releases/latest/download/tmasiaserv-kit.zip" -OutFile $ZipPath

  $SumDownloaded = $false
  try {
    Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$Repo/releases/latest/download/SHA256SUMS.txt" -OutFile $SumPath
    $SumDownloaded = $true
  } catch {
    if (-not $AllowUnverified) {
      throw "SHA256SUMS.txt could not be downloaded ($($_.Exception.Message)). Refusing unverified update (pass -AllowUnverified to override)."
    }
    Write-Warning "SHA256SUMS.txt not found; continuing because -AllowUnverified was specified."
  }

  if ($SumDownloaded) {
    $MatchLine = Get-Content -LiteralPath $SumPath | Where-Object { $_ -match '^[0-9a-fA-F]{64}\s+\*?tmasiaserv-kit\.zip$' } | Select-Object -First 1
    if (-not $MatchLine) {
      throw "SHA256SUMS.txt does not contain a valid SHA-256 entry for tmasiaserv-kit.zip."
    }
    $Expected = ($MatchLine -split "\s+")[0].ToLower()
    $Actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $ZipPath).Hash.ToLower()
    if ($Actual -ne $Expected) {
      throw "SHA-256 mismatch! Expected $Expected, got $Actual."
    }
    Write-Host "SHA-256 checksum verified."
  }

  $Unpacked = Join-Path $TmpDir "unpacked"
  New-Item -ItemType Directory -Force -Path $Unpacked | Out-Null
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  $DestFull = [System.IO.Path]::GetFullPath($Unpacked)
  if (-not $DestFull.EndsWith([System.IO.Path]::DirectorySeparatorChar)) {
    $DestFull += [System.IO.Path]::DirectorySeparatorChar
  }
  $Archive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
  try {
    foreach ($Entry in $Archive.Entries) {
      $Target = [System.IO.Path]::GetFullPath((Join-Path $Unpacked $Entry.FullName))
      if (-not $Target.StartsWith($DestFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Unsafe path in archive: $($Entry.FullName)"
      }
      if ([string]::IsNullOrEmpty($Entry.Name)) {
        New-Item -ItemType Directory -Force -Path $Target | Out-Null
      } else {
        $Parent = Split-Path -Parent $Target
        if (-not (Test-Path $Parent)) { New-Item -ItemType Directory -Force -Path $Parent | Out-Null }
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, $Target, $true)
      }
    }
  } finally {
    $Archive.Dispose()
  }

  $Src = if (Test-Path (Join-Path $Unpacked "tmasiaserv-kit")) { Join-Path $Unpacked "tmasiaserv-kit" } else { $Unpacked }

  Install-Atomic (Join-Path $Src "agent\tmasiaserv_agent.py") (Join-Path $KitDir "agent\tmasiaserv_agent.py")
  Install-Atomic (Join-Path $Src "agent\tmasiaserv_listener.py") (Join-Path $KitDir "agent\tmasiaserv_listener.py")
  Install-Atomic (Join-Path $Src "agent\tmasiaserv_chat.py") (Join-Path $KitDir "agent\tmasiaserv_chat.py")
  if (Test-Path (Join-Path $Src "agent\tmasiaserv_files.py")) {
    Install-Atomic (Join-Path $Src "agent\tmasiaserv_files.py") (Join-Path $KitDir "agent\tmasiaserv_files.py")
  }
  if (Test-Path (Join-Path $Src "agent\modes_spec.json")) {
    Install-Atomic (Join-Path $Src "agent\modes_spec.json") (Join-Path $KitDir "agent\modes_spec.json")
  }
  if (Test-Path (Join-Path $Src "agent\agent.example.json")) {
    Install-Atomic (Join-Path $Src "agent\agent.example.json") (Join-Path $KitDir "agent\agent.example.json")
  }
  # setup.sh / unit template are Linux files, installed so a Windows-managed copy stays complete.
  if (Test-Path (Join-Path $Src "scripts\setup.sh")) {
    Install-Atomic (Join-Path $Src "scripts\setup.sh") (Join-Path $KitDir "scripts\setup.sh")
  }
  $UnitTpl = Join-Path "templates" "tmasiaserv@.service"
  if (Test-Path (Join-Path $Src $UnitTpl)) {
    Install-Atomic (Join-Path $Src $UnitTpl) (Join-Path $KitDir $UnitTpl)
  }
  $WinBat = Join-Path "templates" "run-windows.bat"
  if (Test-Path (Join-Path $Src $WinBat)) {
    Install-Atomic (Join-Path $Src $WinBat) (Join-Path $KitDir $WinBat)
  }
  if (Test-Path (Join-Path $Src "modes")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $KitDir "modes") | Out-Null
    Get-ChildItem -LiteralPath (Join-Path $Src "modes") -File | ForEach-Object {
      Install-Atomic $_.FullName (Join-Path $KitDir ("modes\" + $_.Name))
    }
  }

  Write-Host "Updated tmasiaserv-kit in $KitDir (configs/, agent.json, and data folders were NOT modified)."
  Write-Host "Restart your running tmasiaserv_agent.py window or Task Scheduler task now."
} finally {
  Remove-Item -LiteralPath $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
}
