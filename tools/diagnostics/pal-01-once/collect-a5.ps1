# PAL-01 E6-T03 resource sampler: only explicit disposable local source-runner PIDs, 1 s period.
# Per process: CPU seconds, threads, handles, working set, private bytes, TCP sockets by state.
# Host: CPU %, available memory, kernel pool (paged / nonpaged, host-wide), context switches,
# processor queue length. Every CIM / NetTCP read is independent; a failure records null.
param([Parameter(Mandatory)][int[]]$ProcessId,
      [Parameter(Mandatory)][string]$Output,
      [ValidateRange(1,3600)][int]$Seconds=600)
$ErrorActionPreference = "Stop"
$end = [DateTime]::UtcNow.AddSeconds($Seconds)
while ([DateTime]::UtcNow -lt $end) {
    $now = [DateTime]::UtcNow.ToString("o")
    $perf = [long]([Diagnostics.Stopwatch]::GetTimestamp() * (1e9 / [Diagnostics.Stopwatch]::Frequency))  # = perf_counter_ns (QPC)
    $socks = @{}
    try {
        Get-NetTCPConnection -ErrorAction SilentlyContinue | Where-Object { $_.OwningProcess -in $ProcessId } |
          Group-Object OwningProcess | ForEach-Object {
            $by = [ordered]@{}; $_.Group | Group-Object State | ForEach-Object { $by["$($_.Name)"] = $_.Count }
            $socks["$($_.Name)"] = $by }
    } catch { $socks = $null }
    $rows = @(Get-Process -Id $ProcessId -ErrorAction SilentlyContinue | ForEach-Object {
        [ordered]@{id=$_.Id; cpu_seconds=$_.CPU; thread_count=$_.Threads.Count; handles=$_.HandleCount;
          working_set=$_.WorkingSet64; private_bytes=$_.PrivateMemorySize64;
          tcp=$(if ($socks) { $socks["$($_.Id)"] } else { $null })}
    })
    try { $hostCpu = (Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'").PercentProcessorTime } catch { $hostCpu = $null }
    try {
        $m = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
        $hostMem = [ordered]@{available_bytes=$m.AvailableBytes; committed_bytes=$m.CommittedBytes;
          pool_nonpaged_bytes=$m.PoolNonpagedBytes; pool_paged_bytes=$m.PoolPagedBytes}
    } catch { $hostMem = $null }
    try {
        $sys = Get-CimInstance Win32_PerfFormattedData_PerfOS_System
        $hostSched = [ordered]@{context_switches_per_s=$sys.ContextSwitchesPersec; processor_queue_length=$sys.ProcessorQueueLength}
    } catch { $hostSched = $null }
    [ordered]@{utc=$now; perf_ns=$perf; processes=$rows; host_cpu_pct=$hostCpu; host_mem=$hostMem; host_sched=$hostSched;
      requested=$ProcessId} | ConvertTo-Json -Depth 6 -Compress | Add-Content -Encoding utf8 -LiteralPath $Output
    if ($rows.Count -eq 0) { break }
    Start-Sleep -Seconds 1
}
