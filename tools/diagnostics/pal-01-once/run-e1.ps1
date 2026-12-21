# PAL-01 E1 Windows Source preflight, Recovery 2 (Owner decisions 2026-12-21, D13-D15).
# One job, three fresh process generations in Owner priority order:
#   stack 1 TIMING:      S02 API 1x8 (4) -> S05 API 8x8 (3) -> S05 Browser 8x8 (3) -> S03 API 2x8 (2) -> S04 API 4x8 (2)
#   stack 2 ATTRIBUTION: S02 API (2) -> S05 API (2)
#   stack 3 OFF:         S02 API (4) -> S05 API (3) -> S03 (2) -> S04 (2)   (additional OFF baseline)
# The remaining script budget is checked before every round; a round that does not fit is
# recorded as skipped, never squeezed in. Diagnostic commands (netstat, clock, flush probe)
# each run under their own cap; a cap hit is recorded and does not block the run.
# First natural failure stops the whole job; no retry, no injected delay.
$ErrorActionPreference = 'Stop'
$kit = "$env:RUNNER_TEMP/pal-kit"
$py = "$env:RUNNER_TEMP/.pal-rca-venv/Scripts/python.exe"
$ev = "$env:RUNNER_TEMP/pal-evidence"
$src = (Get-Location).Path
$node = (Get-Command node).Source
$pwshExe = (Get-Command pwsh).Source
$env:PLASMA_FLEET_UI_ENABLED='1'
$env:PLASMA_CONTROL_STATION_MODE='managed'
$env:PLASMA_MANAGER_API_URL='http://127.0.0.1:18180'
$env:PLASMA_MANAGER_PPU_ALIAS='mock-ppu-01'
$env:MOCK_CD_WEB_URL='http://127.0.0.1:15173'
$env:MOCK_CD_CONSOLE_PPU_ALIAS='mock-ppu-01'
$env:PLASMA_INSTALLED_MOCK_FLEET='8x8'
$env:PLASMA_M0_TIMING='1'
$env:PYTHONUNBUFFERED='1'
function Pt([string]$Kind, [string]$Entry, [int]$Ppus, [int]$Rounds) { return @{kind=$Kind; entry=$Entry; ppus=$Ppus; sites=8; rounds=$Rounds} }
$Plan = [ordered]@{
  timing      = @((Pt 'S02' api 1 4), (Pt 'S05api' api 8 3), (Pt 'S05browser' browser 8 3), (Pt 'S03' api 2 2), (Pt 'S04' api 4 2))
  attribution = @((Pt 'S02' api 1 2), (Pt 'S05api' api 8 2))
  off         = @((Pt 'S02' api 1 4), (Pt 'S05api' api 8 3), (Pt 'S03' api 2 2), (Pt 'S04' api 4 2))
}
$Stacks = @($Plan.Keys)
# The run step is capped at 56 min in the workflow (job 65 min) so collection and upload
# always have time. No round starts unless its worst case still ends inside this budget.
$ScriptBudgetMinutes = 50
$RoundReserveMinutes = @{api=2; browser=4}
$StackTeardownMinutes = 2
$jobClock = [Diagnostics.Stopwatch]::StartNew()

function Set-Mode([string]$Mode, [string]$TraceDir) {
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  if ($Mode -ne 'off') { $env:PAL_TRACE_DIR = $TraceDir }
  if ($Mode -eq 'timing') { $env:PAL_E0_ABLATE = 'loop,digest,caller' }
}
function Invoke-Helper([string[]]$HelperArgs) {
  # Helpers are never traced: they are the harness, not the system under test.
  $saved = @($env:PAL_TRACE_DIR, $env:PAL_E0_ABLATE)
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  try { $out = & $py -I "$kit/win_e1.py" @HelperArgs; return @{code=$LASTEXITCODE; out=$out} }
  finally {
    if ($saved[0]) { $env:PAL_TRACE_DIR = $saved[0] }
    if ($saved[1]) { $env:PAL_E0_ABLATE = $saved[1] }
  }
}
function Stamp { return ((Invoke-Helper @('stamp')).out | ConvertFrom-Json) }
$CapErrors = [Collections.ArrayList]::new()
function Invoke-Capped([string]$Exe, [string[]]$ArgList, [int]$Seconds, [string]$OutFile) {
  # Non-essential diagnostic command under its own cap: a hang is recorded, then killed.
  $tmp = "$env:RUNNER_TEMP/capped-$([guid]::NewGuid().ToString('N'))"
  $p = Start-Process -PassThru -NoNewWindow -FilePath $Exe -ArgumentList $ArgList -RedirectStandardOutput "$tmp.out" -RedirectStandardError "$tmp.err"
  $null = $p.Handle  # cache the handle so ExitCode is readable after exit
  $done = $p.WaitForExit($Seconds * 1000)
  if (-not $done) { & taskkill /PID $p.Id /T /F 2>&1 | Out-Null; Start-Sleep -Milliseconds 300 }
  foreach ($f in @("$tmp.out", "$tmp.err")) { if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f | Add-Content -Encoding utf8 -LiteralPath $OutFile; Remove-Item -LiteralPath $f -ErrorAction SilentlyContinue } }
  if (-not $done) {
    $msg = "CAP_EXCEEDED ${Seconds}s: $Exe $($ArgList -join ' ')"
    Add-Content -Encoding utf8 -LiteralPath $OutFile -Value $msg
    $null = $CapErrors.Add(@{utc=[DateTime]::UtcNow.ToString('o'); error=$msg})
    return $null
  }
  return $p.ExitCode
}
function Tcp-Snapshot([string]$Path, [string]$Label) {
  # -n: numeric only (run 50734261365 lost 59 min to reverse name resolution).
  $s = Stamp
  Add-Content -Encoding utf8 -LiteralPath $Path -Value "### $Label perf_ns=$($s.perf_ns) wall_ns=$($s.wall_ns)"
  $null = Invoke-Capped 'netstat' @('-n','-s','-p','tcp') 90 $Path
}
function Invoke-HelperCapped([string[]]$HelperArgs, [int]$Seconds, [string]$OutFile) {
  $saved = @($env:PAL_TRACE_DIR, $env:PAL_E0_ABLATE)
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  try { return Invoke-Capped $py (@('-I', (Arg "$kit/win_e1.py")) + $HelperArgs) $Seconds $OutFile }
  finally {
    if ($saved[0]) { $env:PAL_TRACE_DIR = $saved[0] }
    if ($saved[1]) { $env:PAL_E0_ABLATE = $saved[1] }
  }
}
function Budget-Allows([string]$Entry) {
  return ($jobClock.Elapsed.TotalMinutes + $RoundReserveMinutes[$Entry] + $StackTeardownMinutes) -le $ScriptBudgetMinutes
}
function Kill-Tree($Process) {
  $ErrorActionPreference = 'Continue'
  if ($Process -and -not $Process.HasExited) { & taskkill /PID $Process.Id /T /F 2>&1 | Out-Null }
}
function Stop-StackProcesses([string]$Marker) {
  # Only this job's own stack processes (their command line names this stack's state dir).
  $ErrorActionPreference = 'Continue'
  Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*$Marker*" -and $_.ProcessId -ne $PID } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
function Wait-PortsFree([int]$Seconds = 60) {
  $ports = @(18180, 15173, 18080, 18081, 18082)
  $clock = [Diagnostics.Stopwatch]::StartNew()
  while ($clock.Elapsed.TotalSeconds -lt $Seconds) {
    $busy = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -in $ports })
    if ($busy.Count -eq 0) { return }
    Start-Sleep -Milliseconds 500
  }
  throw "Listeners still bound after stack teardown: $(@($busy | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)/$($_.OwningProcess)" }) -join ', ')"
}
function Arg([string]$x) { return '"' + $x + '"' }

New-Item -ItemType Directory -Force -Path $ev | Out-Null
# Locked trace activation check under -I (same as Source run).
$env:PAL_TRACE_DIR = "$env:RUNNER_TEMP/pal-trace-probe"
& $py -I -c "import sys; assert 'pal_trace' in sys.modules"
if ($LASTEXITCODE) { throw 'trace startup under -I failed' }
Remove-Item Env:PAL_TRACE_DIR
# T02 clock-resolution contract evidence (same interpreter as the Manager).
$null = Invoke-HelperCapped @('clock') 60 "$ev/clock-resolution.json"

$firstFailure = $null
$n = 0
foreach ($mode in $Stacks) {
  $n++
  $sd = "$ev/stack-$('{0:00}' -f $n)-$mode"
  New-Item -ItemType Directory -Path $sd, "$sd/trace" | Out-Null
  $traceDir = "$sd/trace"  # written in place: survives a cancelled job for the upload step
  Set-Mode $mode $traceDir
  $manager = $null; $web = $null; $sampler = $null
  $rounds = @()
  $meta = [ordered]@{mode=$mode; stack=$n; trace_mode_env=@{PAL_TRACE_DIR=[bool]$env:PAL_TRACE_DIR; PAL_E0_ABLATE=$env:PAL_E0_ABLATE}; skipped=@()}
  if (-not (Budget-Allows 'api')) { $meta.skipped += @('whole stack: time budget'); $meta | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 "$sd/meta.json"; continue }
  try {
    Wait-PortsFree
    Write-Host "E1 stack $n mode=$mode begin UTC $([DateTime]::UtcNow.ToString('o'))"
    $manager = Start-Process -PassThru -FilePath $py -ArgumentList @('-B',(Arg "$kit/windows_manager.py"),'--repo',(Arg $src),'--work',(Arg "$env:RUNNER_TEMP/pal-state-$n"),'--catalog',(Arg "$env:RUNNER_TEMP/pal-product.sqlite3")) -RedirectStandardOutput "$env:RUNNER_TEMP/manager-$n.out" -RedirectStandardError "$env:RUNNER_TEMP/manager-$n.err"
    $clock = [Diagnostics.Stopwatch]::StartNew()
    function Wait-Http([string]$Uri,[scriptblock]$Predicate,[int]$Seconds=180) {
      $c = [Diagnostics.Stopwatch]::StartNew()
      while ($c.Elapsed.TotalSeconds -lt $Seconds) {
        if ($manager -and $manager.HasExited) { throw "Source Manager exited: $($manager.ExitCode)" }
        if ($web -and $web.HasExited) { throw "Source Console exited: $($web.ExitCode)" }
        try { $v = Invoke-RestMethod -Uri $Uri -TimeoutSec 2; if (& $Predicate $v) { return $v } } catch {}
        Start-Sleep -Milliseconds 750
      }
      throw "Source setup did not become ready: $Uri"
    }
    $null = Wait-Http 'http://127.0.0.1:18180/api/health/live' { param($x) $x.ok -eq $true }
    for ($i = 1; $i -le 8; $i++) {
      $alias = 'mock-ppu-{0:00}' -f $i
      $null = Wait-Http "http://127.0.0.1:18180/api/registry/$alias/bootstrap" { param($x) $x.pairing.paired -and $x.pairing.device_authenticated -and $x.pairing.ppu_class -eq 'mock' }
    }
    $web = Start-Process -PassThru -FilePath $node -WorkingDirectory "$src/controller/web" -ArgumentList @('node_modules/vite/bin/vite.js','--host','127.0.0.1','--port','15173','--strictPort') -RedirectStandardOutput "$sd/console.out" -RedirectStandardError "$sd/console.err"
    $null = Wait-Http 'http://127.0.0.1:15173/api/fleet' { param($x) $null -ne $x }
    $meta.setup_seconds = $clock.Elapsed.TotalSeconds
    $all = Get-CimInstance Win32_Process
    $roleProcs = @($all | Where-Object { $_.CommandLine -match 'plasma_server\.mock_fleet_role.+--fleet-size 8' -and $_.CommandLine -like "*pal-state-$n*" })
    $roleProcs = @($roleProcs | Where-Object { $_.ProcessId -notin @($roleProcs.ParentProcessId) })
    if ($roleProcs.Count -ne 3) { throw "Expected three shared role workers, observed $($roleProcs.Count)" }
    $managerLeaf = @($all | Where-Object { $_.ParentProcessId -eq $manager.Id -and $_.CommandLine -like "*windows_manager.py*" })
    $managerPid = if ($managerLeaf.Count -eq 1) { [int]$managerLeaf[0].ProcessId } else { [int]$manager.Id }
    $pids = [ordered]@{manager=$managerPid; launcher=$manager.Id; console=$web.Id}
    foreach ($r in $roleProcs) { if ($r.CommandLine -match '--role (\w+)') { $pids[$Matches[1]] = [int]$r.ProcessId } }
    $meta.pids = $pids
    $sampleCmd = "& '$kit/collect-windows.ps1' -ProcessId @($((@($managerPid,$web.Id)+@($roleProcs.ProcessId)) -join ',')) -Output '$sd/windows-perf.jsonl' -Seconds 1800"
    $sampler = Start-Process -PassThru -FilePath $pwshExe -ArgumentList @('-NoProfile','-EncodedCommand',[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($sampleCmd)))

    Tcp-Snapshot "$sd/netstat-tcp.txt" 'stack-begin'
    $roundNo = 0
    foreach ($pt in $Plan[$mode]) {
      for ($k = 1; $k -le $pt.rounds; $k++) {
        if (-not (Budget-Allows $pt.entry)) { $meta.skipped += @("$($pt.kind) round $k/$($pt.rounds): time budget"); continue }
        if ($manager.HasExited -or $web.HasExited -or -not (Get-Process -Id $managerPid -ErrorAction SilentlyContinue)) { throw "Source process did not survive before $($pt.kind) round $k" }
        $roundNo++
        Write-Host "E1 stack $n $mode $($pt.kind) round $k begin UTC $([DateTime]::UtcNow.ToString('o')); Manager PID=$managerPid"
        if ($pt.entry -eq 'api') {
          $out = "$sd/api-$($pt.kind)-$k.json"
          $r = Invoke-Helper @('low','--out',$out,'--rounds','1','--ppus',"$($pt.ppus)",'--sites',"$($pt.sites)",'--kind',$pt.kind,'--first-round',"$roundNo")
          Tcp-Snapshot "$sd/netstat-tcp.txt" "after-$($pt.kind)-$k"
          if ($r.code -eq 2) { $meta.skipped += @("$($pt.kind) round ${k}: BLOCKED helper tool error"); continue }
          if (Test-Path $out) { $rounds += @(Get-Content -Raw $out | ConvertFrom-Json) }
          if ($r.code -eq 1) { throw "Natural failure in $($pt.kind) round $k (stack $n $mode); no rerun" }
          continue
        }
        # Browser 8x8 round (Source workload: same Playwright spec and 5 s wait as run 50600232106).
        Push-Location "$src/controller/web/e2e"
        try {
          $b = Stamp
          $ErrorActionPreference = 'Continue'
          & $node node_modules/@playwright/test/cli.js test --config=playwright.mock-cd.config.ts installed-mock-batch.spec.ts --reporter=line 2>&1 |
            Tee-Object -FilePath "$sd/round-$roundNo.log"
          $testExit = $LASTEXITCODE
          $ErrorActionPreference = 'Stop'
          $e = Stamp
        } finally { Pop-Location }
        $rec = [ordered]@{round=$roundNo; kind=$pt.kind; ppus=8; sites=8; mono_begin_ns=[long]$b.perf_ns; mono_end_ns=[long]$e.perf_ns;
          monotonic_begin_ns=[long]$b.monotonic_ns; monotonic_end_ns=[long]$e.monotonic_ns; wall_begin_ns=[long]$b.wall_ns; wall_end_ns=[long]$e.wall_ns;
          elapsed_s=($e.perf_ns - $b.perf_ns) / 1e9; failure=$null}
        $p = @(Select-String -LiteralPath "$sd/round-$roundNo.log" -Pattern 'Installed Control Station Mock Batch:')
        if ($testExit -ne 0 -or $p.Count -ne 1) { $rec.failure = "Playwright exit $testExit, proofs $($p.Count)" }
        else {
          $proof = ($p[0].Line -replace '^.*Installed Control Station Mock Batch: ','') | ConvertFrom-Json
          $rec.outcome = $proof.outcome; $rec.units = $proof.jobs.Count; $rec.batch_id = $proof.batch_id
          $rec.units_pass = if ($proof.outcome -eq 'PASS') { $proof.jobs.Count } else { $null }
          $rec.safe_off_true = @($proof.jobs | Where-Object { $_.safe_off -eq $true }).Count
          if ($proof.outcome -ne 'PASS' -or $proof.jobs.Count -ne 64 -or $rec.safe_off_true -ne 64) { $rec.failure = 'Batch incomplete or not SAFE_OFF' }
        }
        $rounds += [pscustomobject]$rec
        Tcp-Snapshot "$sd/netstat-tcp.txt" "after-$($pt.kind)-$k"
        if ($rec.failure) { throw "Natural failure in $($pt.kind) round $k (stack $n $mode): $($rec.failure); no rerun" }
        Start-Sleep -Seconds 5
      }
    }
  } catch {
    $firstFailure = "stack $n ($mode): $($_.Exception.Message)"
    $meta.failure = $firstFailure
    Write-Warning $firstFailure
  } finally {
    # Flush probe before stopping (kill skips atexit), then stop the whole tree, then copy.
    if ($mode -ne 'off') { $null = Invoke-HelperCapped @('probe') 60 "$sd/probe.log" }
    $meta.probe_end = (Stamp)
    foreach ($p in @($sampler, $web, $manager)) { Kill-Tree $p }
    Stop-StackProcesses "pal-state-$n"
    # Manager logs stay in RUNNER_TEMP: export only M0 timing lines, plus a tail on failure.
    foreach ($f in @("manager-$n.err","manager-$n.out")) {
      $lp = "$env:RUNNER_TEMP/$f"
      if (Test-Path -LiteralPath $lp) {
        Select-String -LiteralPath $lp -Pattern 'PLASMA_M0 ' | ForEach-Object { $_.Line } | Add-Content -Encoding utf8 "$sd/m0.log"
        if ($meta.failure) { Get-Content -LiteralPath $lp -Tail 300 | Set-Content -Encoding utf8 "$sd/$f.tail" }
      }
    }
    ConvertTo-Json -InputObject @($rounds) -Depth 6 | Set-Content -Encoding utf8 "$sd/rounds.json"
    $meta | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 "$sd/meta.json"
  }
  if ($firstFailure) { break }
}
@{first_failure=$firstFailure; stacks_planned=$Stacks; stacks_run=$n; cap_errors=@($CapErrors); script_minutes=$jobClock.Elapsed.TotalMinutes} | ConvertTo-Json | Set-Content -Encoding utf8 "$ev/e1-summary.json"
# Explicit exit: never let a teardown tool's exit code (taskkill) decide the step result.
if ($firstFailure) { Write-Warning "E1 stopped at first natural failure: $firstFailure"; exit 3 }
exit 0
