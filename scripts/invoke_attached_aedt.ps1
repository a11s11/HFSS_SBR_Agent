[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][ValidateRange(1,65535)][int]$Port,
  # Use AedtProcessId internally because PowerShell's automatic $PID variable
  # is read-only and case-insensitive.  The Pid alias preserves the interface.
  [Parameter(Mandatory=$true)][Alias('Pid')]
  [ValidateRange(1,2147483647)][int]$AedtProcessId,
  [Parameter(Mandatory=$true)][ValidateRange(0,2147483647)][int]$SessionId,
  [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$DesktopConfiguration,
  # SENSITIVE: a persisted identity evidence file contains the local account,
  # AEDT PID/session/port, creation time, and desktop configuration.  Omit this
  # option for the default ephemeral file, which is always deleted.
  [Parameter(Mandatory=$false)][string]$PersistIdentityEvidencePath
)

$ErrorActionPreference = 'Stop'
$ExpectedVersion = '2026.1'
$CliPath = Join-Path $PSScriptRoot 'hfss_sbr.py'
if (-not (Test-Path -LiteralPath $CliPath -PathType Leaf)) {
  throw 'The fixed sibling hfss_sbr.py CLI is missing.'
}

$PersistIdentityEvidence = -not [string]::IsNullOrWhiteSpace(
  $PersistIdentityEvidencePath
)
$PersistentEvidencePath = $null
$PersistentEvidenceTemporaryPath = $null
$PersistentEvidenceCommitted = $false
if ($PersistIdentityEvidence) {
  $RequestedPathRoot = [IO.Path]::GetPathRoot(
    $PersistIdentityEvidencePath
  )
  $IsDriveAbsolute = $RequestedPathRoot -match '^[A-Za-z]:[\\/]$'
  $IsUncAbsolute = $RequestedPathRoot -match (
    '^[\\/]{2}[^\\/]+[\\/][^\\/]+[\\/]$'
  )
  if (-not ($IsDriveAbsolute -or $IsUncAbsolute)) {
    throw 'PersistIdentityEvidencePath must be an absolute path.'
  }
  $RequestedPersistentPath = [IO.Path]::GetFullPath(
    $PersistIdentityEvidencePath
  )
  $PersistentParent = [IO.Path]::GetDirectoryName(
    $RequestedPersistentPath
  )
  $PersistentLeaf = [IO.Path]::GetFileName($RequestedPersistentPath)
  if (
    [string]::IsNullOrWhiteSpace($PersistentParent) -or
    [string]::IsNullOrWhiteSpace($PersistentLeaf) -or
    -not (Test-Path -LiteralPath $PersistentParent -PathType Container)
  ) {
    throw 'PersistIdentityEvidencePath parent directory must already exist.'
  }
  if ($PersistentLeaf.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0) {
    throw 'PersistIdentityEvidencePath file name is invalid.'
  }
  $ResolvedPersistentParent = (
    Get-Item -LiteralPath $PersistentParent -ErrorAction Stop
  ).FullName
  $PersistentEvidencePath = Join-Path (
    $ResolvedPersistentParent
  ) $PersistentLeaf
  if (Test-Path -LiteralPath $PersistentEvidencePath) {
    throw 'PersistIdentityEvidencePath exists; refusing to overwrite it.'
  }
}

$Process = Get-Process -Id $AedtProcessId -ErrorAction Stop
if ($Process.ProcessName -notmatch '^(ansysedt|ansysedtsv|electronicsdesktop)$') {
  throw 'The PID does not belong to an approved AEDT process name.'
}
if ($Process.SessionId -ne $SessionId) {
  throw 'The PID does not belong to the requested Windows session.'
}
$ProductVersion = (Get-Item -LiteralPath $Process.Path -ErrorAction Stop).VersionInfo.ProductVersion
if ([string]::IsNullOrWhiteSpace($ProductVersion) -or $ProductVersion -notmatch '^2026\.1(?:\.|$)') {
  throw 'The AEDT executable is not version 2026.1.'
}

$Listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
  Where-Object {
    $_.OwningProcess -eq $AedtProcessId -and
    ($_.LocalAddress -eq '127.0.0.1' -or $_.LocalAddress -eq '::1')
  }
if (-not $Listener) {
  throw 'The localhost listener, port, and PID do not match.'
}

$CimProcess = Get-CimInstance Win32_Process -Filter (
  'ProcessId=' + $AedtProcessId
)
if (-not $CimProcess) {
  throw 'The process identity record is unavailable.'
}
$Owner = Invoke-CimMethod -InputObject $CimProcess -MethodName GetOwner
if ($Owner.ReturnValue -ne 0 -or [string]::IsNullOrWhiteSpace($Owner.User)) {
  throw 'The process owner could not be verified.'
}
$OwnerName = $Owner.Domain + '\' + $Owner.User
$CreationUtc = ([Management.ManagementDateTimeConverter]::ToDateTime(
  $CimProcess.CreationDate
)).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')

$Python = Get-Command python -ErrorAction Stop
$ReceiptPath = Join-Path ([IO.Path]::GetTempPath()) (
  'hfss_sbr_attached_pre_' + [guid]::NewGuid().ToString('N') + '.json'
)
$EvidencePath = $ReceiptPath + '.identity.json'
$StderrPath = $ReceiptPath + '.stderr.txt'
$Evidence = [ordered]@{
  schema_version = 'hfss_sbr_agent/desktop_identity_evidence/v1'
  created_utc = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
  host = 'localhost'
  transport = 'DesktopPlugin'
  version = $ExpectedVersion
  pid = $AedtProcessId
  port = $Port
  user = $OwnerName
  session = $SessionId
  creation_time = $CreationUtc
  desktop_configuration = $DesktopConfiguration
  source_wrapper = 'invoke_attached_aedt.ps1'
  profile = [ordered]@{
    profile_id = 'hfss-2026.1-live'
    configured_product_version = '2026.1'
    actual_product_version = $ProductVersion
    host_adapter_id = 'hfss-2026.1-bundled-cpython-desktopplugin'
    frozen_sbr_contract_sha256 = (
      '34A78FBBB3CFE97BD8C4E1D372C5872BD36EC1146C464A7185F81B0870726661'
    )
    capability_state = 'current_live_contract'
  }
}
$Evidence | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $EvidencePath -Encoding ASCII
$InvokeArgs = @(
  $CliPath, 'attached-pre',
  '--identity-evidence', $EvidencePath,
  '--receipt', $ReceiptPath
)
try {
  & $Python.Source @InvokeArgs 2> $StderrPath
  $ExitCode = $LASTEXITCODE
  $StderrText = ''
  if (Test-Path -LiteralPath $StderrPath) {
    $StderrText = Get-Content -LiteralPath $StderrPath -Raw
  }
  if ($ExitCode -ne 0 -or -not [string]::IsNullOrWhiteSpace($StderrText)) {
    throw ('Identity contract failed: ' + $StderrText)
  }
  $Receipt = Get-Content -LiteralPath $ReceiptPath -Raw | ConvertFrom-Json
  $ReceiptUtc = [DateTime]::Parse(
    $Receipt.created_utc,
    [Globalization.CultureInfo]::InvariantCulture,
    [Globalization.DateTimeStyles]::AdjustToUniversal
  )
  if (((Get-Date).ToUniversalTime() - $ReceiptUtc).TotalSeconds -gt 60) {
    throw 'The attached-pre receipt is stale.'
  }
  if (
    $Receipt.version -ne $ExpectedVersion -or
    $Receipt.pid -ne $AedtProcessId -or
    $Receipt.port -ne $Port -or
    $Receipt.user -ne $OwnerName -or
    $Receipt.session -ne $SessionId -or
    $Receipt.creation_time -ne $CreationUtc -or
    $Receipt.desktop_configuration -ne $DesktopConfiguration -or
    $Receipt.profile.profile_id -ne 'hfss-2026.1-live' -or
    $Receipt.profile.configured_product_version -ne $ExpectedVersion -or
    $Receipt.profile.actual_product_version -ne $ProductVersion -or
    $Receipt.profile.host_adapter_id -ne (
      'hfss-2026.1-bundled-cpython-desktopplugin'
    ) -or
    $Receipt.profile.frozen_sbr_contract_sha256 -ne (
      '34A78FBBB3CFE97BD8C4E1D372C5872BD36EC1146C464A7185F81B0870726661'
    ) -or
    $Receipt.profile.capability_state -ne 'current_live_contract' -or
    $Receipt.lifecycle_semantics -ne 'release_only' -or
    $Receipt.wrapper_asserted_identity -ne $true -or
    $Receipt.identity_evidence_contract_verified -ne $true -or
    $Receipt.live_process_verified_by_cli -ne $false -or
    $Receipt.attached -ne $false
  ) {
    throw 'The attached-pre receipt identity does not match the verified process.'
  }
  if ($PersistIdentityEvidence) {
    # SENSITIVE: retain only because the caller supplied an explicit path.
    # Copy within the destination directory, then atomically move without
    # overwrite so a failed verification never creates a formal identity file.
    Write-Warning (
      'Persisting sensitive local AEDT identity evidence at the explicit path.'
    )
    $PersistentEvidenceTemporaryPath = Join-Path (
      $ResolvedPersistentParent
    ) (
      '.' + $PersistentLeaf + '.tmp-' + [guid]::NewGuid().ToString('N')
    )
    Copy-Item -LiteralPath $EvidencePath -Destination (
      $PersistentEvidenceTemporaryPath
    ) -ErrorAction Stop
    if (Test-Path -LiteralPath $PersistentEvidencePath) {
      throw 'PersistIdentityEvidencePath appeared during validation; refusing overwrite.'
    }
    [IO.File]::Move(
      $PersistentEvidenceTemporaryPath,
      $PersistentEvidencePath
    )
    $PersistentEvidenceTemporaryPath = $null
    $PersistentEvidenceCommitted = $true
  }
  $Receipt
}
finally {
  if (
    -not $PersistentEvidenceCommitted -and
    -not [string]::IsNullOrWhiteSpace($PersistentEvidenceTemporaryPath) -and
    (Test-Path -LiteralPath $PersistentEvidenceTemporaryPath)
  ) {
    Remove-Item -LiteralPath $PersistentEvidenceTemporaryPath -Force `
      -ErrorAction SilentlyContinue
  }
  if (Test-Path -LiteralPath $StderrPath) {
    Remove-Item -LiteralPath $StderrPath -Force -ErrorAction SilentlyContinue
  }
  if (Test-Path -LiteralPath $ReceiptPath) {
    Remove-Item -LiteralPath $ReceiptPath -Force -ErrorAction SilentlyContinue
  }
  if (Test-Path -LiteralPath $EvidencePath) {
    Remove-Item -LiteralPath $EvidencePath -Force -ErrorAction SilentlyContinue
  }
}
