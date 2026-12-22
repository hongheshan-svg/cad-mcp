# Example: ./scripts/win/measure_chatgpt_memory.ps1 -Samples 60 -IntervalSeconds 10 > memory.jsonl
# CIM process ancestry can differ from Task Manager's application grouping.
# Only collect names and counters, never window titles, paths or command lines.
param(
    [ValidateRange(1, 10000)][int]$Samples = 1,
    [ValidateRange(1, 3600)][int]$IntervalSeconds = 10
)
$ErrorActionPreference = 'Stop'
for ($i = 0; $i -lt $Samples; $i++) {
    if ($i) { Start-Sleep -Seconds $IntervalSeconds }
    $start = Get-Date
    $processes = Get-CimInstance Win32_Process -Property Name,ProcessId,ParentProcessId,CreationDate
    $tree = @{}
    foreach ($p in $processes) {
        if ($p.Name -eq 'ChatGPT.exe') { $tree[$p.ProcessId] = $p }
    }
    do {
        $previous = $tree.Count
        foreach ($p in $processes) {
            $parent = $tree[$p.ParentProcessId]
            if ($parent -and $p.CreationDate -ge $parent.CreationDate) {
                $tree[$p.ProcessId] = $p
            }
        }
    } while ($previous -lt $tree.Count)
    $rows = @(foreach ($c in Get-CimInstance Win32_PerfFormattedData_PerfProc_Process) {
        $p = $tree[$c.IDProcess]
        if ($p -and ($c.Name -replace '#\d+$','') -eq ($p.Name -replace '\.exe$','')) {
            [pscustomobject]@{
                name = $p.Name
                pid = $p.ProcessId
                parent = $p.ParentProcessId
                started = $p.CreationDate.ToString('o')
                residentMiB = $c.WorkingSetPrivate / 1MB
                committedMiB = $c.PrivateBytes / 1MB
            }
        }
    })
    $os = Get-CimInstance Win32_OperatingSystem -Property FreePhysicalMemory,TotalVisibleMemorySize
    [pscustomobject]@{
        time = $start.ToString('o')
        availableMiB = $os.FreePhysicalMemory / 1024
        totalMiB = $os.TotalVisibleMemorySize / 1024
        expectedProcesses = $tree.Count
        measuredProcesses = $rows.Count
        residentMiB = ($rows | Measure-Object residentMiB -Sum).Sum
        committedMiB = ($rows | Measure-Object committedMiB -Sum).Sum
        processes = @($rows | Sort-Object residentMiB -Descending)
    } | ConvertTo-Json -Depth 4 -Compress
}
