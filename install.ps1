param(
    [string]$ReleaseArchiveUrl = "",
    [switch]$SkipImageBuild
)

$ErrorActionPreference = "Stop"
$PluginRoot = $PSScriptRoot
$VenvDir = Join-Path $PluginRoot ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $PluginRoot "requirements.txt"
$McpConfigPath = Join-Path $PluginRoot "mcp_config.json"
$ImagesDir = Join-Path $PluginRoot "images"
$ArchivePath = Join-Path $ImagesDir "whale-desktop-v1.1.tar.gz"
$ManifestPath = Join-Path $ImagesDir "manifest.json"
$DockerDir = Join-Path $PluginRoot "docker"
$ImageTag = "whale-desktop:v1.1"

Write-Host "[1/5] Checking Python 3.10+ on Windows..." -ForegroundColor Cyan
$pyLauncherArgs = @()
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pyCmd) {
    $pyExe = $pyCmd.Source
} else {
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if (-not $pyLauncher) {
        throw "Python 3.10+ was not found in PATH. Install Python from python.org first."
    }
    $pyExe = $pyLauncher.Source
    $pyLauncherArgs = @("-3")
}
$pyVerOut = & $pyExe @pyLauncherArgs -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
$parts = $pyVerOut.Split('.')
if ([int]$parts[0] -lt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -lt 10)) {
    throw "Python 3.10+ required (found $pyVerOut)."
}
Write-Host "  Found Python $pyVerOut via $pyExe" -ForegroundColor Gray

Write-Host "[2/5] Setting up isolated .venv and installing requirements.txt..." -ForegroundColor Cyan
if (-not (Test-Path $VenvPy)) {
    & $pyExe @pyLauncherArgs -m venv $VenvDir
}
& $VenvPy -m pip install --upgrade pip
& $VenvPy -m pip install -r $ReqFile
if ($LASTEXITCODE -ne 0) { throw "Failed to install Python dependencies from requirements.txt" }

Write-Host "[3/5] Updating mcp_config.json (UTF-8 without BOM) to use local .venv..." -ForegroundColor Cyan
$mcpCfg = @{
    mcpServers = @{
        "whale-desktop" = @{
            command = $VenvPy
            args = @('${PLUGIN_ROOT}\bin\whale_mcp.py')
            env = @{
                WHALE_DESKTOP_DATA = '${PLUGIN_DATA}'
                PYTHONIOENCODING = "utf-8"
                PYTHONUNBUFFERED = "1"
                PYTHONUTF8 = "1"
            }
        }
    }
}
$jsonText = $mcpCfg | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText($McpConfigPath, $jsonText + "`n", (New-Object System.Text.UTF8Encoding($false)))

if (-not $SkipImageBuild) {
    Write-Host "[4/5] Checking Docker Desktop..." -ForegroundColor Cyan
    docker info --format "{{.ServerVersion}}" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  Docker Desktop is not running. Start Docker Desktop manually and re-run install.ps1." -ForegroundColor Yellow
        exit 1
    }

    Write-Host "[5/5] Preparing Docker image ($ImageTag)..." -ForegroundColor Cyan
    if (-not (Test-Path $ImagesDir)) { New-Item -ItemType Directory -Path $ImagesDir | Out-Null }

    if ($ReleaseArchiveUrl -and -not (Test-Path $ArchivePath)) {
        if ($ReleaseArchiveUrl -notmatch '^https?://') {
            throw "ReleaseArchiveUrl must be an http:// or https:// URL."
        }
        Write-Host "  Downloading prebuilt release archive..." -ForegroundColor Yellow
        Invoke-WebRequest -Uri $ReleaseArchiveUrl -OutFile $ArchivePath
    }

    if (Test-Path $ArchivePath) {
        Write-Host "  Verifying and loading Docker image from $ArchivePath..." -ForegroundColor Yellow
        & $VenvPy -c "
import gzip, hashlib, json, pathlib, subprocess, sys
arch = pathlib.Path(sys.argv[1])
man_p = pathlib.Path(sys.argv[2])
expected = None
if man_p.exists():
    m = json.loads(man_p.read_text(encoding='utf-8'))
    if m.get('archive') == arch.name:
        expected = m.get('tar_sha256')
p = subprocess.Popen(['docker', 'load'], stdin=subprocess.PIPE)
sha = hashlib.sha256()
with gzip.open(arch, 'rb') as gz:
    while True:
        chunk = gz.read(1048576)
        if not chunk:
            break
        sha.update(chunk)
        try:
            p.stdin.write(chunk)
        except BrokenPipeError:
            break
p.stdin.close()
rc = p.wait()
if rc != 0:
    sys.exit(rc)
if expected and sha.hexdigest().lower() != expected.lower():
    print(f'SHA-256 mismatch: expected {expected}, got {sha.hexdigest()}', file=sys.stderr)
    sys.exit(2)
" $ArchivePath $ManifestPath
        if ($LASTEXITCODE -ne 0) { throw "Failed to restore/verify Docker image from $ArchivePath" }
    } else {
        Write-Host "  Building Docker image $ImageTag locally from docker/Dockerfile..." -ForegroundColor Yellow
        docker build -t $ImageTag $DockerDir
        if ($LASTEXITCODE -ne 0) { throw "Docker build failed." }
    }
} else {
    Write-Host "[4/5-5/5] Skipping Docker image build (-SkipImageBuild)." -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "Whale Desktop v1.1 installation complete! Enable/reload the plugin in Antigravity Customizations." -ForegroundColor Green
