param(
    [string]$Version = "0.0.0-dev",
    [string]$PythonVersion = "3.12.10",
    [string]$WinSwVersion = "v2.12.0"
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BuildRoot = Join-Path $RepoRoot "build\windows"
$CacheDir = Join-Path $BuildRoot "cache"
$StagingDir = Join-Path $BuildRoot "staging"
$DistDir = Join-Path $RepoRoot "dist"
$PythonDir = Join-Path $StagingDir "python"

# Derive 4-part numeric version for Windows VersionInfoVersion
$NumericVersion = "0.0.0.0"
if ($Version -match "^(\d+)\.(\d+)\.(\d+)") {
    $NumericVersion = "$($Matches[1]).$($Matches[2]).$($Matches[3]).0"
}

Write-Host "Building terminator Windows installer (Version=$Version, Numeric=$NumericVersion)"

if (Test-Path $StagingDir) {
    Remove-Item -Recurse -Force $StagingDir
}
New-Item -ItemType Directory -Force -Path $CacheDir, $StagingDir, $DistDir, $PythonDir | Out-Null

# 1. Download Python 3.12 Windows embeddable zip
$PythonZipName = "python-$PythonVersion-embed-amd64.zip"
$PythonZipPath = Join-Path $CacheDir $PythonZipName
if (-not (Test-Path $PythonZipPath)) {
    $PythonUrl = "https://www.python.org/ftp/python/$PythonVersion/$PythonZipName"
    Write-Host "Downloading $PythonUrl ..."
    Invoke-WebRequest -Uri $PythonUrl -OutFile $PythonZipPath
}

Write-Host "Extracting embeddable Python to $PythonDir ..."
Expand-Archive -Path $PythonZipPath -DestinationPath $PythonDir -Force

# Configure python312._pth so bundled Lib\site-packages is used while staying isolated
$PthFile = Get-ChildItem -Path $PythonDir -Filter "python*._pth" | Select-Object -First 1
if (-not $PthFile) {
    throw "Could not find python*._pth in $PythonDir"
}
$PthContent = @"
python312.zip
.
..
Lib\site-packages
import site
"@
Set-Content -Path $PthFile.FullName -Value $PthContent -Encoding ASCII

# 2. Install Python dependencies into bundled Lib\site-packages
$SitePackagesDir = Join-Path $PythonDir "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $SitePackagesDir | Out-Null

Write-Host "Installing requirements.txt into $SitePackagesDir ..."
python -m pip install --upgrade pip
python -m pip install `
    --no-cache-dir `
    --target $SitePackagesDir `
    --platform win_amd64 `
    --python-version 3.12 `
    --only-binary=:all: `
    -r (Join-Path $RepoRoot "requirements.txt")

# 3. Download WinSW-x64.exe
$WinSwPath = Join-Path $CacheDir "WinSW-x64.exe"
if (-not (Test-Path $WinSwPath)) {
    $WinSwUrl = "https://github.com/winsw/winsw/releases/download/$WinSwVersion/WinSW-x64.exe"
    Write-Host "Downloading $WinSwUrl ..."
    Invoke-WebRequest -Uri $WinSwUrl -OutFile $WinSwPath
}
Copy-Item $WinSwPath (Join-Path $StagingDir "TerminatorService.exe") -Force
Copy-Item (Join-Path $PSScriptRoot "TerminatorService.xml.template") (Join-Path $StagingDir "TerminatorService.xml.template") -Force

# 4. Copy application files
Write-Host "Copying application source ..."
Copy-Item (Join-Path $RepoRoot "manage.py") $StagingDir -Force
Copy-Item (Join-Path $RepoRoot ".env.example") $StagingDir -Force
Copy-Item (Join-Path $RepoRoot "terminator_project") (Join-Path $StagingDir "terminator_project") -Recurse -Force
Copy-Item (Join-Path $RepoRoot "syncer") (Join-Path $StagingDir "syncer") -Recurse -Force
Set-Content -Path (Join-Path $StagingDir "VERSION") -Value $Version -Encoding UTF8

# Remove any __pycache__ or test data from staging
Get-ChildItem -Path $StagingDir -Include "__pycache__" -Recurse -Directory | Remove-Item -Recurse -Force

# 5. Collect static files and run Django check using the BUNDLED isolated Python
$TempDataDir = Join-Path $BuildRoot "collectstatic_data"
New-Item -ItemType Directory -Force -Path $TempDataDir | Out-Null
$BundledPython = Join-Path $PythonDir "python.exe"

$env:DATA_DIR = $TempDataDir
$env:SECRET_KEY = "build-only-placeholder"
$env:DEBUG = "false"
try {
    Write-Host "Running collectstatic with bundled Python ..."
    & $BundledPython -I (Join-Path $StagingDir "manage.py") collectstatic --noinput
    if ($LASTEXITCODE -ne 0) { throw "collectstatic failed" }

    Write-Host "Running Django check with bundled Python ..."
    & $BundledPython -I (Join-Path $StagingDir "manage.py") check
    if ($LASTEXITCODE -ne 0) { throw "manage.py check failed" }
}
finally {
    Remove-Item Env:DATA_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:SECRET_KEY -ErrorAction SilentlyContinue
    Remove-Item Env:DEBUG -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $TempDataDir -ErrorAction SilentlyContinue
}

# 6. Compile Inno Setup installer
$Iscc = Get-Command iscc.exe -ErrorAction SilentlyContinue
if (-not $Iscc) {
    $DefaultIscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
    if (Test-Path $DefaultIscc) {
        $Iscc = $DefaultIscc
    } else {
        throw "Inno Setup compiler (iscc.exe) not found."
    }
} else {
    $Iscc = $Iscc.Source
}

Write-Host "Compiling Inno Setup installer with $Iscc ..."
& $Iscc `
    "/DAppVersion=$Version" `
    "/DNumericVersion=$NumericVersion" `
    "/DStagingDir=$StagingDir" `
    "/DOutputDir=$DistDir" `
    (Join-Path $PSScriptRoot "terminator.iss")
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed" }

$Installer = Get-ChildItem -Path $DistDir -Filter "terminator-*-windows-amd64-setup.exe" | Select-Object -First 1
if (-not $Installer) {
    throw "Expected installer executable not found in $DistDir"
}
Write-Host "Built installer: $($Installer.FullName)"
