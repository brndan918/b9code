param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$FileName
)

$OutputEncoding = [System.Text.Encoding]::UTF8

if (-not [System.IO.Path]::HasExtension($FileName)) {
    $FileName += ".txt"
}

$tempPath = [System.Environment]::GetEnvironmentVariable("TEMP", "User")
$filePath = Join-Path -Path $tempPath -ChildPath $FileName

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