param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$FileName
)

$OutputEncoding = [System.Text.Encoding]::UTF8

# Caller passes a full path (api.py decides the location). Bare file names fall back to the current process TEMP.
if ([System.IO.Path]::IsPathRooted($FileName)) {
    $filePath = $FileName
} else {
    if (-not [System.IO.Path]::HasExtension($FileName)) {
        $FileName += ".txt"
    }
    $filePath = Join-Path -Path $env:TEMP -ChildPath $FileName
}

if (Test-Path -Path $filePath) {
    $targetText = Get-Content -Path $filePath -Raw -Encoding utf8

    try {
        [void][scriptblock]::Create($targetText)
        Write-Host "PASS!" -ForegroundColor Green
    }
    catch {
        Write-Host "ERROR!" -ForegroundColor Red
        $_ | Out-Default
    }
} else {
    Write-Host "CANNOT FIND PATH: $filePath" -ForegroundColor Yellow
}