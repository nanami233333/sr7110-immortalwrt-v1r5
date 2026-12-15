# Build SR7110/SR7115 One-Click Flashing System (Tests + ARM64 static helper + Windows EXE)
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    Write-Host "Running Python unit tests..."
    python -m unittest discover -s tests -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Unit tests failed" }

    Write-Host "Compiling static AArch64 native flasher (assets/sr7110_flash_b)..."
    python -m ziglang cc -target aarch64-linux-musl -std=c11 -Os -static -s -Wall -Wextra -Werror native/sr7110_flash_b.c -o assets/sr7110_flash_b
    if ($LASTEXITCODE -ne 0) { throw "Target helper compilation failed" }

    Write-Host "Packaging SR7110-SSH-Flasher.exe via PyInstaller..."
    python -m PyInstaller --noconfirm --clean SR7110-SSH-Flasher.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller packaging failed" }

    Get-Item "dist/SR7110-SSH-Flasher.exe" | Format-Table Name, Length, LastWriteTime
} finally {
    Pop-Location
}
