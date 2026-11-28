# Sweep dead-locked agent worktree records.
#
# 'git worktree prune' never removes a LOCKED worktree entry, even when its folder is
# gone. Claude Code locks the worktree it makes for a subagent run with
# 'isolation: worktree', with a reason like "claude agent agent-<id> (pid N)". When that
# process dies without unlocking and the folder is deleted, the record and its
# 'worktree-agent-*' branch stay in the repo forever.
#
# This unlocks and prunes a record ONLY when all of these hold:
#   1. the worktree is locked
#   2. its folder no longer exists
#   3. the lock reason names a pid, "(pid N)", and no process with that pid is running
# A lock with no pid, or a live pid, is left alone. The record's branch, if it matches
# -BranchPattern, is then deleted with 'git branch -d', which refuses a branch that is
# not fully merged. Such a branch survives and is reported.
#
# Usage:
#   powershell -File tools/prune_dead_locked_worktrees.ps1 [-Repo <path>] [-DryRun]
#                    [-BranchPattern 'worktree-agent-*']
#
# Works in Windows PowerShell 5.1 and PowerShell 7. ASCII only on purpose: 5.1 reads a
# .ps1 file without a BOM as the system code page.
param(
  [string]$Repo = '.',
  [switch]$DryRun,
  [string]$BranchPattern = 'worktree-agent-*'
)
# 'Continue', not 'Stop': git writes normal progress to stderr, which 5.1 would turn
# into a fatal error under 'Stop'. Exit codes are checked explicitly instead.
$ErrorActionPreference = 'Continue'

$entries = @(); $cur = $null
foreach ($line in (git -C $Repo worktree list --porcelain 2>$null)) {
  if ($line -like 'worktree *') {
    $cur = [PSCustomObject]@{ Path = $line.Substring(9).Trim(); Branch = $null; Locked = $false; Reason = '' }
    $entries += $cur
  }
  elseif ($cur -and $line -like 'branch refs/heads/*') { $cur.Branch = $line.Substring(18).Trim() }
  elseif ($cur -and ($line -eq 'locked' -or $line -like 'locked *')) {
    $cur.Locked = $true
    if ($line.Length -gt 7) { $cur.Reason = $line.Substring(7).Trim() }
  }
}
if ($LASTEXITCODE -ne 0) {
  Write-Host ("Not a git repository, or git failed: " + $Repo)
  exit 2
}

$found = 0; $unlocked = @()
foreach ($e in ($entries | Where-Object { $_.Locked })) {
  if (Test-Path -LiteralPath $e.Path) { continue }                     # folder still there
  if ($e.Reason -notmatch '\(pid (\d+)\)') { continue }                # no pid recorded
  if (Get-Process -Id ([int]$Matches[1]) -ErrorAction SilentlyContinue) { continue }   # holder alive
  $found++
  if ($DryRun) {
    $note = ''
    if ($e.Branch -and $e.Branch -like $BranchPattern) { $note = " (and branch " + $e.Branch + " if merged)" }
    Write-Host ("[dry run] would unlock + prune dead-locked worktree record: " + $e.Path + $note)
    continue
  }
  git -C $Repo worktree unlock $e.Path 2>$null
  if ($LASTEXITCODE -eq 0) { $unlocked += $e }
  else { Write-Host ("Could not unlock " + $e.Path) }
}

if ($unlocked.Count) {
  git -C $Repo worktree prune 2>$null
  foreach ($e in $unlocked) {
    $msg = "Pruned dead-locked worktree record: " + $e.Path
    if ($e.Branch -and $e.Branch -like $BranchPattern) {
      git -C $Repo branch -d $e.Branch 2>$null | Out-Null
      if ($LASTEXITCODE -eq 0) { $msg += " (merged branch " + $e.Branch + " deleted)" }
      else { $msg += "; branch " + $e.Branch + " NOT deleted: it holds unmerged commits, review it" }
    }
    Write-Host $msg
  }
}
if ($found -eq 0) { Write-Host "No dead-locked worktree records." }
exit 0
