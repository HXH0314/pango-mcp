# SPDX-License-Identifier: MIT
# Copyright (c) 2026 玄戈星算（西安）科技有限公司
# Dismiss official cdt_dbg batch-mode dialogs that otherwise block the Tcl
# batch flow: the "JTAG Chain" scan confirmation and Tcl error message boxes.
# Confirms only cdt_dbg dialogs that are clearly the JTAG Chain dialog or an
# error message box (has an OK button).
param([int]$TimeoutSeconds = 600)
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$okCn = [string]([char]0x786E) + [string]([char]0x5B9A)
$okCond = New-Object System.Windows.Automation.OrCondition(
  (New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, 'OK')),
  (New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty, $okCn))
)
$jtagCond = New-Object System.Windows.Automation.PropertyCondition(
  [System.Windows.Automation.AutomationElement]::NameProperty, 'JTAG Chain')
$errorPattern = 'Fail to execute TCL command|exec unsuccessfully|\bE: |\bW: |illegal|invalid|not exist|doesn.t exist|isn.t matching|mismatch|not match|error|warning|failed|fail'
function Invoke-OkButton($button, $label) {
  $pat = $null
  if ($button -and $button.TryGetCurrentPattern(
      [System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {
    $pat.Invoke()
    Write-Output "dismissed dialog $label"
  }
}
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Milliseconds 400
  foreach ($p in @(Get-Process -Name cdt_dbg -ErrorAction SilentlyContinue)) {
    $roots = New-Object System.Collections.ArrayList
    if ($p.MainWindowHandle -ne 0) {
      try { [void]$roots.Add([System.Windows.Automation.AutomationElement]::FromHandle(
        $p.MainWindowHandle)) } catch {}
    }
    try {
      $procCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ProcessIdProperty, $p.Id)
      $tops = [System.Windows.Automation.AutomationElement]::RootElement.FindAll(
        [System.Windows.Automation.TreeScope]::Children, $procCond)
      foreach ($top in $tops) { [void]$roots.Add($top) }
    } catch {}
    foreach ($root in $roots) {
      try {
        # 1) The "JTAG Chain" scan-result dialog (the original reliable path).
        $jtag = $root.FindFirst(
          [System.Windows.Automation.TreeScope]::Descendants, $jtagCond)
        if ($jtag) {
          $ok = $jtag.FindFirst(
            [System.Windows.Automation.TreeScope]::Descendants, $okCond)
          if (-not $ok) {
            $ok = $root.FindFirst(
              [System.Windows.Automation.TreeScope]::Descendants, $okCond)
          }
          if ($ok) { Invoke-OkButton $ok "JTAG Chain (pid $($p.Id))" }
          continue
        }
        # 2) Error message boxes: a window/panel containing OK and error text.
        $all = $root.FindAll(
          [System.Windows.Automation.TreeScope]::Descendants,
          [System.Windows.Automation.Condition]::TrueCondition)
        $errorSeen = $false
        $title = [string]$root.Current.Name
        if ($title -and ($title -match $errorPattern)) { $errorSeen = $true }
        if (-not $errorSeen) {
          foreach ($el in $all) {
            $name = [string]$el.Current.Name
            if ($name -and ($name -match $errorPattern)) {
              $errorSeen = $true
              break
            }
          }
        }
        if ($errorSeen) {
          $ok = $root.FindFirst(
            [System.Windows.Automation.TreeScope]::Descendants, $okCond)
          if ($ok) { Invoke-OkButton $ok "error (pid $($p.Id))" }
        }
      } catch {}
    }
  }
}
