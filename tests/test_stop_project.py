"""Stop-script process selection and shutdown flow on fake process snapshots only."""
import base64
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which('powershell.exe') or shutil.which('pwsh')
PRELUDE = r"""
. ./scripts/stop-project.ps1
$projectRoot = 'C:\House Project [dev]'
$py = '"' + $projectRoot + '\.venv\Scripts\python.exe"'
$pw = $projectRoot + '\.venv\Lib\site-packages\playwright\driver'
$node = '"' + $pw + '\node.exe" "' + $pw + '\package\cli.js" run-driver'
$driver = $py + ' "' + $projectRoot + '\server\browser_driver.py" run-driver'
$bg = '--remote-debugging-pipe --window-position=-32000,-32000'
$profileDir = $projectRoot + '\data\'
$chrome = 'chrome.exe "' + '--user-data-dir=' + $profileDir + 'chrome_profile_w6_aux" ' + $bg
$edge = 'msedge.exe --user-data-dir="' + $profileDir + 'edge_profile_listings_d_cityfeet" ' + $bg
function New-Entry($id,$parent,$name,$cmd) {
    [pscustomobject]@{ ProcessId=$id; ParentProcessId=$parent; Name=$name; CommandLine=$cmd;
        CreationDate=[datetime]'2026-12-20' + [timespan]::FromSeconds($id) }
}
function Get-ProjectSnapshot { throw 'Real snapshot not allowed in unit tests' }
function Stop-ProjectMember { throw 'Real stop not allowed in unit tests' }
function Invoke-LocalTaskApi { throw 'Real HTTP not allowed in unit tests' }
"""


@unittest.skipUnless(SHELL, 'PowerShell required')
class StopProjectTests(unittest.TestCase):
    def run_script(self, script):
        encoded = base64.b64encode((PRELUDE + script).encode('utf-16le')).decode('ascii')
        result = subprocess.run([SHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                 '-EncodedCommand', encoded], cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        return result.stdout.decode(errors='replace').strip()

    def test_exact_project_with_spaces_orphans_and_unrelated_sessions(self):
        result = self.run_script(r"""
$all = @(
    New-Entry 10 1 'python.exe' ($py + ' -B run.py')
    New-Entry 11 10 'python.exe' $driver
    New-Entry 12 11 'node.exe' $node
    New-Entry 13 12 'chrome.exe' $chrome
    New-Entry 14 13 'chrome.exe' '--type=renderer'
    New-Entry 15 14 'chrome.exe' '--type=utility'
    New-Entry 16 1 'msedge.exe' $edge
    New-Entry 17 16 'msedge.exe' '--type=gpu-process'
    New-Entry 18 1 'chrome.exe' ('--type=crashpad-handler --user-data-dir="' + $profileDir + 'chrome_profile"')
    New-Entry 19 1 'node.exe' $node
    New-Entry 20 1 'python.exe' 'C:\other\python.exe run.py'
    New-Entry 21 1 'python.exe' ($py + ' C:\other\run.py')
    New-Entry 22 1 'python.exe' ($py + ' _crexi_login.py')
    New-Entry 23 22 'node.exe' $node
    New-Entry 24 23 'chrome.exe' ($chrome + ' --remote-debugging-port=9333')
    New-Entry 25 24 'chrome.exe' ('--type=renderer --user-data-dir="' + $profileDir + 'chrome_profile"')
    New-Entry 26 1 'chrome.exe' $chrome.Replace('chrome_profile_w6_aux','chrome_profile_private')
    New-Entry 27 1 'msedge.exe' $edge.Replace('Project [dev]', 'Project [dev] backup')
    New-Entry 28 1 'chrome.exe' $chrome.Replace($bg, '--remote-debugging-pipe')
    New-Entry 29 1 'python.exe' ($py + ' -c "print(''run.py'')"')
    New-Entry 30 1 'python.exe' ('C:\Python\python.exe "' + $projectRoot + '\run.py"')
    New-Entry 31 32 'msedge.exe' '--type=renderer'
    New-Entry 32 1 'msedge.exe' $edge
    New-Entry 33 1 'node.exe' 'node.exe other.js run-driver'
    New-Entry 34 1 'python.exe' ($py + ' unrelated_run.py')
    New-Entry 35 13 'chrome.exe' 'chrome.exe'
)
(Select-ProjectProcesses $all $projectRoot).Id -join ','
""")
        self.assertEqual(result, '10,11,12,13,14,15,16,17,18,19,30,32')

    def test_dry_run_never_contacts_or_stops_the_service(self):
        result = self.run_script(r"""
function Get-ProjectSnapshot { New-Entry 10 1 'python.exe' ($py + ' run.py') }
(Invoke-ProjectCleanup -Preview).Kind
""")
        self.assertEqual(result, 'Server')

    def test_graceful_stop_precedes_forced_cleanup_of_project_only(self):
        result = self.run_script(r"""
$script:steps = @()
$script:count = 0
function Get-ProjectSnapshot {
    $script:count++
    if ($script:count -eq 1) {
        New-Entry 10 1 'python.exe' ($py + ' run.py')
        New-Entry 11 1 'msedge.exe' $edge
    }
    New-Entry 12 1 'python.exe' 'C:\other\python.exe run.py'
}
function Get-NetTCPConnection { [pscustomobject]@{OwningProcess=10} }
function Invoke-LocalTaskApi($path,$method) {
    if ($path -eq 'status' -and -not $script:steps.Count) {
        return [pscustomobject]@{task_running=$true;task_id='1234abcd'}
    }
    if ($method -eq 'POST') { $script:steps += $path }
    return [pscustomobject]@{task_running=$false;running=$false}
}
function Stop-ProjectMember($item) { $script:steps += $item.Id }
$null = Invoke-ProjectCleanup
$script:steps -join ','
""")
        self.assertEqual(result, 'tasks/1234abcd/stop,10,11')

    def test_auxiliary_stop_passes_email_id_and_isolates_other_errors(self):
        result = self.run_script(r"""
function Get-NetTCPConnection { [pscustomobject]@{OwningProcess=10} }
function Start-Sleep {}
$script:calls = @()
function Invoke-LocalTaskApi($path, $method, $body) {
    $script:calls += $path
    if ($method -eq 'POST') {
        if ($path -eq 'email-enrich/stop') { $script:calls += $body.job_id }
        if ($path -eq 'history/correct-addresses/stop') { throw "unavailable" }
    } elseif (@($script:calls | Where-Object { $_ -eq $path }).Count -eq 1) {
        return [pscustomobject]@{task_running=$true;task_id='feedcafe';running=$true;job_id='job-42'}
    } else { return [pscustomobject]@{task_running=$false;running=$false} }
}
Request-ProjectStop @([pscustomobject]@{Id=10}) 3>$null
$script:calls -join ','
""")
        self.assertEqual(result, 'status,tasks/feedcafe/stop,email-enrich/status,email-enrich/stop,job-42,'
                         'history/correct-addresses/status,history/correct-addresses/stop,'
                         'status,email-enrich/status,history/correct-addresses/status')

    def test_foreign_listener_and_access_denied_are_not_reported_as_success(self):
        result = self.run_script(r"""
function Get-ProjectSnapshot { New-Entry 10 1 'python.exe' ($py + ' run.py') }
function Get-NetTCPConnection { [pscustomobject]@{OwningProcess=999} }
function Invoke-LocalTaskApi { Write-Output 'unexpected HTTP'; $script:called=$true }
function Stop-ProjectMember($item) {}
function Start-Sleep {}
try { Invoke-ProjectCleanup } catch { if (-not $script:called) { $_.Exception.Message } }
""")
        self.assertIn('1 project processes remain', result)
