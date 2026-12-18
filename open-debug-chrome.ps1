$debugProfile = Join-Path $env:TEMP "chrome-bot-cdp"
New-Item -ItemType Directory -Force -Path $debugProfile | Out-Null

$chromePaths = @(
  "C:\Program Files\Google\Chrome\Application\chrome.exe",
  "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
)
$chromeExe = $chromePaths | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $chromeExe) {
  Write-Host "Google Chrome tidak ditemukan di path standar." -ForegroundColor Red
  exit 1
}

Write-Host "Membuka Chrome dengan Remote Debugging port 9222..." -ForegroundColor Cyan
Write-Host "Jika memakai mode ini, isi BROWSER_CDP_ENDPOINT=http://localhost:9222 di .env lalu restart bot." -ForegroundColor Yellow
Start-Process -FilePath $chromeExe -ArgumentList "--remote-debugging-port=9222", "--user-data-dir=`"$debugProfile`"", "https://drive.google.com"
