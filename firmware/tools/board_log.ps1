# Logs the board's USB serial (COM22) with timestamps to firmware/logs/ (soak test).
#   powershell -ExecutionPolicy Bypass -File firmware\tools\board_log.ps1 [-Port COM22] [-Hours 24.5]
param([string]$Port = 'COM22', [double]$Hours = 24.5)
$logDir = Join-Path $PSScriptRoot '..\logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$out = Join-Path $logDir ("board_" + (Get-Date -Format 'yyyy-MM-dd_HH-mm') + ".log")
$end = (Get-Date).AddHours($Hours)
$buf = ''
while ((Get-Date) -lt $end) {
  try {
    $p = New-Object System.IO.Ports.SerialPort $Port, 115200
    $p.DtrEnable = $true; $p.ReadTimeout = 500; $p.Open()
    Add-Content $out ("{0:o} [log] opened {1}" -f (Get-Date), $Port)
    while ((Get-Date) -lt $end) {
      $buf += $p.ReadExisting()
      while (($i = $buf.IndexOf("`n")) -ge 0) {
        $line = $buf.Substring(0, $i).TrimEnd("`r"); $buf = $buf.Substring($i + 1)
        if ($line) { Add-Content $out ("{0:o} {1}" -f (Get-Date), $line) }
      }
      Start-Sleep -Milliseconds 200
    }
    $p.Close()
  } catch {
    Add-Content $out ("{0:o} [log] {1}" -f (Get-Date), $_.Exception.Message)
    Start-Sleep 10      # port busy or board re-enumerating: retry
  }
}
