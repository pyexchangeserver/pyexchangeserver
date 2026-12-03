# RemoveDevice.ps1 - pyexchangeserver replacement for the stock MS-ASPROV
# SUT-control script (which remotes into Exchange and runs
# Remove-ActiveSyncDevice for the partnership matching a DeviceType).
#
# Here the same effect comes from `pyexchange-admin remove-device`, which
# deletes the user's device rows (per-device sync state cascades) in the
# SQLite store the live server has open; see DeleteDevice.ps1 for why the
# concurrent access is safe (WAL + busy_timeout + BEGIN IMMEDIATE) and for
# the full PTF 1.0.7500.0 PowerShell-adapter contract notes (same-named
# runspace variables, LAST pipeline object is the bool return,
# $PTFProp_<Name> for properties).
#
# The C# signature here differs from MS-ASCMD's DeleteDevice
# (IMS-ASPROVSUTControlAdapter.cs): RemoveDevice(serverComputerName,
# userEmail, userPassword, deviceType) - so the runspace variables are
# $serverComputerName, $userEmail, $userPassword, $deviceType (NOT
# $userName/$userDomain). $userEmail is already the full mailbox address;
# no Domain recombination is needed.
#
# INTERIM SCOPE: `pyexchange-admin remove-device <address> [--device-id ID]`
# (cmd_remove_device in src/pyexchangeserver/admin/cli.py) filters by device
# ID, not DeviceType, and has no device-type filter yet - so this script
# removes ALL of the user's device partnerships and ignores $deviceType.
# That is acceptable for the enabled MS-ASPROV selection (S01/S03 cleanup
# between cases); the S02 remote-wipe cases that would care about targeting
# a specific device are not enabled yet.
#
# $serverComputerName and $userPassword are deliberately unused: SUT control
# reaches the store through the admin CLI on the same machine, not through a
# remoted, authenticated session.

$script:ErrorActionPreference = "Stop"

# Repo checkout holding the uv-managed venv. Overridable via a ptfconfig
# <Property name="PyExchangeRepoRoot" .../>; defaults to the GitHub Actions
# checkout ($env:GITHUB_WORKSPACE, set for every step of a workflow job).
$repoRoot = $PTFProp_PyExchangeRepoRoot
if ([string]::IsNullOrEmpty($repoRoot)) { $repoRoot = $env:GITHUB_WORKSPACE }
if ([string]::IsNullOrEmpty($repoRoot)) {
    throw "cannot locate the pyexchangeserver checkout: set ptfconfig property PyExchangeRepoRoot or GITHUB_WORKSPACE"
}

# The server's data directory (interop/boot_server.py --work-dir). Overridable
# via ptfconfig property PyExchangeDataDir, then the workflow-level SUT_DIR
# env var; the hardcoded fallback matches SUT_DIR in the interop workflows.
$dataDir = $PTFProp_PyExchangeDataDir
if ([string]::IsNullOrEmpty($dataDir)) { $dataDir = $env:SUT_DIR }
if ([string]::IsNullOrEmpty($dataDir)) { $dataDir = "C:\interop-sut" }

# MS-ASPROV hands us the full mailbox address directly.
$mailbox = $userEmail

# Point the admin CLI at the live server's store (SQLAlchemy URL, forward slashes).
$dbPath = (Join-Path $dataDir "interop.db") -replace "\\", "/"
# NOTE: $env: writes outlive this per-call runspace (shared testhost process); safe while every SUT script sets this same value.
$env:PYEXCHANGE_DATABASE_URL = "sqlite+pysqlite:///$dbPath"

# Windows PowerShell 5.1 turns a native command's redirected stderr into
# ErrorRecords, which ErrorActionPreference=Stop makes terminating - so the
# preference is relaxed just around the call, stderr is parked in a temp file
# for diagnostics, and failure is judged on the exit code alone.
$stderrFile = Join-Path ([System.IO.Path]::GetTempPath()) ("pyexadmin-" + [Guid]::NewGuid().ToString("N") + ".err")
$ErrorActionPreference = "Continue"
$stdout = & uv run --quiet --frozen --directory $repoRoot pyexchange-admin remove-device $mailbox 2>$stderrFile
$exitCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
$stderr = if (Test-Path $stderrFile) { [string](Get-Content $stderrFile -Raw) } else { "" }
Remove-Item $stderrFile -Force -ErrorAction SilentlyContinue

if ($exitCode -ne 0) {
    throw "pyexchange-admin remove-device $mailbox failed (exit ${exitCode}): $stdout $stderr"
}

# Removing zero devices is success, matching the stock script (its foreach
# over an empty device list still returns $true).
return $true
