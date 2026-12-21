# Sample only explicit disposable local source-runner PIDs.
param([Parameter(Mandatory)][int[]]$ProcessId,
      [Parameter(Mandatory)][string]$Output,
      [ValidateRange(1,3600)][int]$Seconds=120)
$ErrorActionPreference = "Stop"
$end = [DateTime]::UtcNow.AddSeconds($Seconds)
while ([DateTime]::UtcNow -lt $end) {
    $now = [DateTime]::UtcNow.ToString("o")
    $rows = @(Get-Process -Id $ProcessId -ErrorAction SilentlyContinue | ForEach-Object {
        [ordered]@{id=$_.Id; cpu_seconds=$_.CPU; thread_count=$_.Threads.Count; handles=$_.HandleCount;
          working_set=$_.WorkingSet64; private_bytes=$_.PrivateMemorySize64}
    })
    try {
        $disks = @(Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'" |
          Select-Object DiskReadBytesPersec,DiskWriteBytesPersec,DiskReadsPersec,DiskWritesPersec,CurrentDiskQueueLength)
    } catch {
        $disks = @(); Write-Warning "Windows disk perf counters not available"
    }
    try {
        $hostCpu = (Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'").PercentProcessorTime
    } catch { $hostCpu = $null }
    try {
        $sys = Get-CimInstance Win32_PerfFormattedData_PerfOS_System
        $hostSched = [ordered]@{context_switches_per_s=$sys.ContextSwitchesPersec; processor_queue_length=$sys.ProcessorQueueLength}
    } catch { $hostSched = $null }
    [ordered]@{utc=$now; processes=$rows; host_disk=$disks; host_cpu_pct=$hostCpu; host_sched=$hostSched; requested=$ProcessId} |
      ConvertTo-Json -Depth 5 -Compress | Add-Content -Encoding utf8 -LiteralPath $Output
    if ($rows.Count -eq 0) { break }
    Start-Sleep -Seconds 1
}
