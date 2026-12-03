# AccountOnlyWipeData.ps1 - pyexchangeserver stub replacement for the stock
# MS-ASPROV SUT-control script (which remotes into Exchange and runs
# Clear-MobileDevice -AccountOnly to queue an account-only remote wipe for a
# DeviceType).
#
# Remote-wipe machinery (AccountOnlyRemoteWipe provisioning status, wipe
# queueing) is not in the server yet, and the MSASPROV_S02_* remote-wipe
# cases are not in the enabled selection. The stub exists so PTF
# PowerShell-adapter construction and run-dir staging stay uniform: PTF
# requires a same-named .ps1 for every method declared on
# IMS_ASPROVSUTControlAdapter, whether or not a selected case invokes it.
#
# PTF 1.0.7500.0 PowerShell-adapter contract (see DeleteDevice.ps1 for the
# full notes): the C# parameters arrive as same-named runspace variables -
# here $serverComputerName, $userEmail, $userPassword, $deviceType (same
# signature as RemoveDevice.ps1) - and the LAST object left in the pipeline
# is the bool return value. All four parameters are deliberately unused.

return $true
