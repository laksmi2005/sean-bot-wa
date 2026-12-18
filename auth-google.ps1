Set-Location -Path $PSScriptRoot
Write-Host "Menjalankan login OAuth Google Workspace (Drive, Docs, Sheets, Gmail)..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe .\python\auth_google.py
