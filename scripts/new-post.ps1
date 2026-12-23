param(
    [string]$Date = '',
    [switch]$NoOpen
)

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot

$hugoCmd = Get-Command hugo -ErrorAction SilentlyContinue
if ($hugoCmd) {
    $hugoExe = $hugoCmd.Source
} else {
    $fallback = 'D:\HUGOblog\hugo_extended_0.125.4_windows-amd64\hugo.exe'
    if (Test-Path -LiteralPath $fallback) {
        $hugoExe = $fallback
    } else {
        Write-Host '错误：未找到 hugo.exe。请确认已安装 Hugo 并加入 PATH。' -ForegroundColor Red
        exit 1
    }
}

$dateStr = if ($Date) { $Date } else { Get-Date -Format 'yyyy.MM.dd' }
$postsDir = Join-Path $repoRoot 'content\zh\posts'
$relPath = "content/zh/posts/$dateStr.md"
$targetFile = Join-Path $postsDir "$dateStr.md"
$shouldCreate = $true

if (Test-Path -LiteralPath $targetFile) {
    Write-Host "今日文章已存在: $relPath" -ForegroundColor Yellow
    Write-Host '[1] 直接在 Obsidian 中打开现有文章（默认，直接回车）'
    Write-Host "[2] 自动编号新建一篇（如 $dateStr-2.md）"
    Write-Host '[Q] 取消退出'
    $choice = Read-Host '请选择'
    if ([string]::IsNullOrWhiteSpace($choice) -or $choice.Trim() -eq '1') {
        $shouldCreate = $false
    } elseif ($choice.Trim() -eq '2') {
        $n = 2
        while (Test-Path -LiteralPath (Join-Path $postsDir "$dateStr-$n.md")) {
            $n++
        }
        $relPath = "content/zh/posts/$dateStr-$n.md"
        $targetFile = Join-Path $postsDir "$dateStr-$n.md"
        $shouldCreate = $true
    } else {
        Write-Host '已取消。'
        exit 0
    }
}

if ($shouldCreate) {
    Push-Location $repoRoot
    try {
        & $hugoExe new $relPath
        if ($LASTEXITCODE -ne 0) {
            Write-Host "错误：hugo new 执行失败（退出码 $LASTEXITCODE）。" -ForegroundColor Red
            exit $LASTEXITCODE
        }
    } finally {
        Pop-Location
    }
    Write-Host "已创建: $targetFile" -ForegroundColor Green
}

if ($NoOpen) {
    exit 0
}

# Check if target file belongs to a registered Obsidian vault
$inObsidianVault = $false
$obsidianJsonPath = Join-Path $env:APPDATA 'obsidian\obsidian.json'
if (Test-Path -LiteralPath $obsidianJsonPath) {
    try {
        $obsidianConfig = Get-Content -LiteralPath $obsidianJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($obsidianConfig.vaults) {
            $normalizedTarget = [System.IO.Path]::GetFullPath($targetFile)
            foreach ($prop in $obsidianConfig.vaults.PSObject.Properties) {
                $vaultPath = $prop.Value.path
                if (-not $vaultPath) { continue }
                $normalizedVault = [System.IO.Path]::GetFullPath($vaultPath).TrimEnd('\') + '\'
                if ($normalizedTarget.StartsWith($normalizedVault, [System.StringComparison]::OrdinalIgnoreCase)) {
                    $inObsidianVault = $true
                    break
                }
            }
        }
    } catch {
        $inObsidianVault = $false
    }
}

if ($inObsidianVault) {
    $uri = 'obsidian://open?path=' + [Uri]::EscapeDataString($targetFile)
    Start-Process $uri
    Write-Host "已在 Obsidian 中打开: $targetFile" -ForegroundColor Green
    Start-Sleep -Milliseconds 800
} else {
    Write-Host ''
    Write-Host "文章已就绪: $targetFile" -ForegroundColor Cyan
    Write-Host '提示：当前 Obsidian 尚未登记 D:\HUGOblog\blog\content\zh 作为本地仓库。' -ForegroundColor Yellow
    Write-Host '在 Obsidian 中将该文件夹「打开为本地仓库」后，下次双击此脚本即可直接用 Obsidian 自动打开新文章。' -ForegroundColor Yellow
    Start-Process explorer.exe -ArgumentList "/select,`"$targetFile`""
    Read-Host '按回车键关闭窗口' | Out-Null
}
