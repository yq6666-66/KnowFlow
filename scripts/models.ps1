param(
    [string]$Destination = $(if ($env:KF_MODELS) { $env:KF_MODELS } else {
        Join-Path (Split-Path -Parent $PSScriptRoot) '.local/models'
    }),
    [switch]$VerifyOnly,
    [switch]$IncludeOcr
)

$ErrorActionPreference = 'Stop'

function Install-KnowFlowWeight {
    param([string]$Group, [string]$Revision, [string]$Artifact, [long]$Bytes, [string]$Sha256)
    $directory = Join-Path $Destination $Group
    $name = Split-Path -Leaf $Artifact
    $target = Join-Path $directory $name
    $source = "$Revision/$Artifact"
    $partial = "$target.part"
    if (Test-Path -LiteralPath $target -PathType Leaf) {
        if ((Get-Item -LiteralPath $target).Length -ne $Bytes -or
            (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $Sha256) {
            throw "Existing $target does not match the pinned model. Keep it aside before retrying."
        }
        Write-Host "Verified $Group/$name"
        return
    }
    if ($VerifyOnly) { throw "Missing $target" }
    [void][IO.Directory]::CreateDirectory($directory)
    for ($attempt = 1; $attempt -le 16; $attempt++) {
        $start = if (Test-Path -LiteralPath $partial) { (Get-Item -LiteralPath $partial).Length } else { 0 }
        if ($start -eq $Bytes) { break }
        if ($start -gt $Bytes) { throw "Invalid partial download $partial" }
        Write-Host "Downloading $Group/$name from byte $start of $Bytes"
        # Request a fresh redirect per attempt. Never print signed storage URLs.
        & curl.exe --fail --silent --location --proto '=https' --proto-redir '=https' --continue-at - --connect-timeout 20 --speed-limit 20480 --speed-time 40 --max-time 300 --output $partial $source
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 2
    }
    if (!(Test-Path -LiteralPath $partial) -or (Get-Item -LiteralPath $partial).Length -ne $Bytes) {
        throw "Incomplete $Group/$name. Rerun this script to resume."
    }
    if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $Sha256) {
        throw "Checksum mismatch for $partial. The file was not activated."
    }
    Move-Item -LiteralPath $partial -Destination $target
    Write-Host "Verified $Group/$name"
}

$e5 = 'https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3'
$bge = 'https://huggingface.co/BAAI/bge-reranker-base/resolve/2cfc18c9415c912f9d8155881c133215df768a70'
Install-KnowFlowWeight e5 $e5 'tokenizer.json' 17082730 '0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39'
Install-KnowFlowWeight e5 $e5 'onnx/model.onnx' 470268510 'ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665'
Install-KnowFlowWeight bge $bge 'tokenizer.json' 17098107 '9eb652ac4e40cc093272bbbe0f55d521cf67570060227109b5cdc20945a4489e'
Install-KnowFlowWeight bge $bge 'onnx/model.onnx' 1112459588 '15b9a8c3da82eddf263df571281166e00e9308fe19d077084b642ebfcaf06d2b'
if ($IncludeOcr) {
    $ocr = 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0'
    Install-KnowFlowWeight tessdata $ocr 'chi_sim.traineddata' 2469156 'a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730'
}
