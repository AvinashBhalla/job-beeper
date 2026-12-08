$ErrorActionPreference = 'Stop'

$localData = Join-Path $env:LOCALAPPDATA 'BreakUpRadarLocal'
$credentialPath = Join-Path $localData 'oci-smtp.credential.xml'
New-Item -ItemType Directory -Force -Path $localData | Out-Null

Write-Host 'Enter the OCI-generated SMTP credential. The password is encrypted for this Windows account.'
$username = (Read-Host 'SMTP username').Trim()
if (-not $username) { throw 'SMTP username is required.' }
$password = Read-Host 'SMTP password' -AsSecureString
if (-not $password -or $password.Length -eq 0) { throw 'SMTP password is required.' }

$credential = [System.Management.Automation.PSCredential]::new($username, $password)
$credential | Export-Clixml -LiteralPath $credentialPath -Force

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$acl = Get-Acl -LiteralPath $credentialPath
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner([System.Security.Principal.NTAccount]::new($currentUser))
$rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
  $currentUser,
  [System.Security.AccessControl.FileSystemRights]::FullControl,
  [System.Security.AccessControl.AccessControlType]::Allow
)
$acl.SetAccessRule($rule)
Set-Acl -LiteralPath $credentialPath -AclObject $acl

Write-Host "Saved an encrypted SMTP credential outside the repository: $credentialPath"
Write-Host 'Restart the local app with scripts/run-local-dev.ps1 to enable password reset email.'
