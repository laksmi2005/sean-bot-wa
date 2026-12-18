Set-Location -Path $PSScriptRoot
$profileDir = Join-Path $PSScriptRoot "browser-profile"
New-Item -ItemType Directory -Force -Path $profileDir | Out-Null

$chromePaths = @(
  "C:\Program Files\Google\Chrome\Application\chrome.exe",
  "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
)
$chromeExe = $chromePaths | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $chromeExe) {
  Write-Host "Google Chrome tidak ditemukan di path standar." -ForegroundColor Red
  exit 1
}

Write-Host "Membuka Chrome khusus Bot WA (profil: $profileDir)..." -ForegroundColor Cyan
Write-Host "Silakan login ke Google Drive, Gmail, YouTube, atau sosmed di jendela ini, lalu tutup jika sudah selesai." -ForegroundColor Yellow
Start-Process -FilePath $chromeExe -ArgumentList "--user-data-dir=`"$profileDir`"", "https://drive.google.com"
