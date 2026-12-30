#Requires -Version 7
<#
.SYNOPSIS
  Signs files with Acrotron's certificate in Azure Artifact Signing (formerly Trusted Signing).

.DESCRIPTION
  Uses signtool.exe of the Windows SDK with the Artifact Signing client library, adds an RFC 3161
  timestamp and verifies each file afterwards. It signs as the identity the Azure CLI is logged in
  with (azure/login in the workflow). See BUILD.md, "Code signing".

  Based on eng/sign-authenticode.ps1 in acrotron/attenix-studio.

.EXAMPLE
  ./.github/scripts/sign-authenticode.ps1 Output/aye-chat-setup.exe
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory, ValueFromRemainingArguments)]
  [string[]]$Files
)

$ErrorActionPreference = 'Stop'

$Endpoint = 'https://eus.codesigning.azure.net/'
$Account = 'Acrotron'
$CertificateProfile = 'Attenix'
$Timestamp = 'http://timestamp.acs.microsoft.com'
$ClientVersion = '1.0.146'
$ClientSha256 = '7761E5D8F31E54B764DA21D33CD8B0A2940E1B05526C7DFCB5E94B0431426F70'

$temp = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [System.IO.Path]::GetTempPath() }
$client = Join-Path $temp "aye-artifact-signing-$ClientVersion"
$dlib = Join-Path $client 'bin\x64\Azure.CodeSigning.Dlib.dll'
$metadata = Join-Path $client 'metadata.json'

if (-not (Test-Path -LiteralPath $dlib)) {
  New-Item -ItemType Directory -Force -Path $client | Out-Null
  $package = Join-Path $client 'client.zip'
  $feed = 'https://api.nuget.org/v3-flatcontainer/microsoft.artifactsigning.client'
  Invoke-WebRequest "$feed/$ClientVersion/microsoft.artifactsigning.client.$ClientVersion.nupkg" -OutFile $package
  $hash = (Get-FileHash -LiteralPath $package -Algorithm SHA256).Hash
  if ($hash -ne $ClientSha256) {
    throw "Microsoft.ArtifactSigning.Client $ClientVersion has the SHA-256 $hash, not the pinned one."
  }
  Expand-Archive -LiteralPath $package -DestinationPath $client -Force
  if (-not (Test-Path -LiteralPath $dlib)) {
    throw "The Artifact Signing client holds no $dlib."
  }
}

# Only the Azure CLI login is tried; probing the other credential types would slow signing down.
@{
  Endpoint               = $Endpoint
  CodeSigningAccountName = $Account
  CertificateProfileName = $CertificateProfile
  ExcludeCredentials     = @(
    'EnvironmentCredential', 'WorkloadIdentityCredential', 'ManagedIdentityCredential',
    'SharedTokenCacheCredential', 'VisualStudioCredential', 'VisualStudioCodeCredential',
    'AzurePowerShellCredential', 'AzureDeveloperCliCredential', 'InteractiveBrowserCredential'
  )
} | ConvertTo-Json | Set-Content -LiteralPath $metadata -Encoding utf8NoBOM

# signtool.exe (x64) of the newest installed Windows SDK.
$kits = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
$signtool = Get-ChildItem -LiteralPath $kits -Directory -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -match '^10\.' } |
  Sort-Object { [version]$_.Name } -Descending |
  ForEach-Object { Join-Path $_.FullName 'x64\signtool.exe' } |
  Where-Object { Test-Path -LiteralPath $_ } |
  Select-Object -First 1
if (-not $signtool) {
  throw "No signtool.exe of the Windows SDK under $kits."
}

foreach ($file in $Files) {
  $path = (Resolve-Path -LiteralPath $file).Path
  & $signtool sign /v /fd SHA256 /tr $Timestamp /td SHA256 /dlib $dlib /dmdf $metadata $path
  if ($LASTEXITCODE -ne 0) {
    throw "signtool could not sign $path (exit code $LASTEXITCODE)."
  }
  & $signtool verify /pa /tw $path
  if ($LASTEXITCODE -ne 0) {
    throw "The signature of $path does not verify (exit code $LASTEXITCODE)."
  }
  $signature = Get-AuthenticodeSignature -LiteralPath $path
  if ($signature.Status -ne 'Valid' -or -not $signature.TimeStamperCertificate) {
    throw "The signature of $path is $($signature.Status), or it has no timestamp."
  }
  Write-Host "Signed by: $($signature.SignerCertificate.Subject)"
}
