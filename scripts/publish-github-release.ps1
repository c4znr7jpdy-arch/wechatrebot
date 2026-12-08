$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$publisher = Join-Path $PSScriptRoot "publish_github_release.py"
$publishExitCode = 1

$interactive = $args.Count -eq 0
if ($interactive) {
    Write-Host "GitHub 更新发布"
    Write-Host "1. 发布完整应用（默认：运行环境独立复用）"
    Write-Host "2. 仅生成完整应用候选（不上传）"
    Write-Host "3. 继续上次发布 / 验证已手动上传的文件"
    Write-Host "4. 回滚线上稳定清单"
    Write-Host "5. 登记已发布完整 staging 为组件基线"
    Write-Host "6. 检查组件基线兼容性（不构建）"
    Write-Host "7. 只发布管理器更新"
    Write-Host "8. 发布旧模式组件更新"
    Write-Host "9. 快速分层 A/B 更新（日常推荐：仅传改动层）"
    Write-Host "10. 过渡双协议发布（1.0.33 老版本 + 分层 A/B）"
    Write-Host "0. 退出"
    $choice = Read-Host "请选择"
    switch ($choice) {
        { $_ -in "1", "2" } {
            $releaseTitle = Read-Host "更新标题"
            $releaseNote = Read-Host "给用户看的更新说明"
            $runtimeSource = Read-Host "日常更新直接回车；首次拆分输入已有运行环境目录；依赖变化输入 重建环境"
            $args = @("--application", "--title", $releaseTitle, "--note", $releaseNote)
            if ($runtimeSource.Trim() -eq "重建环境") { $args += "--refresh-environment" }
            elseif ($runtimeSource.Trim()) { $args += @("--runtime-root", $runtimeSource.Trim('"')) }
            if ($choice -eq "2") { $args += "--dry-run" }
        }
        "3" {
            $candidateDirectory = Read-Host "粘贴上次输出的产物目录（含 publish-candidate.json）"
            $args = @("--resume", "--output", $candidateDirectory.Trim('"'))
        }
        "4" {
            $rollbackVersion = Read-Host "输入要恢复的版本号"
            $args = @("--rollback", $rollbackVersion)
        }
        "5" {
            $baselineSource = Read-Host "粘贴已发布完整包的 staging 目录（不是本机安装目录）"
            $args = @("--register-baseline", $baselineSource.Trim('"'))
        }
        "6" { $args = @("--plan") }
        "7" {
            $releaseTitle = Read-Host "更新标题"
            $releaseNote = Read-Host "给用户看的更新说明"
            $args = @("--manager-only", "--title", $releaseTitle, "--note", $releaseNote)
        }
        "8" {
            $releaseTitle = Read-Host "更新标题"
            $releaseNote = Read-Host "给用户看的更新说明"
            $args = @("--component-only", "--title", $releaseTitle, "--note", $releaseNote)
        }
        { $_ -in "9", "10" } {
            $releaseTitle = Read-Host "更新标题"
            $releaseNote = Read-Host "给用户看的更新说明"
            $modeFlag = if ($choice -eq "10") { "--dual-protocol" } else { "--layered" }
            $args = @($modeFlag, "--title", $releaseTitle, "--note", $releaseNote)
            $shellAnswer = Read-Host "日常直接回车复用固定壳；需要重建运行壳输入 重建壳"
            if ($shellAnswer.Trim() -eq "重建壳") { $args += "--refresh-shell" }
        }
        default { exit 0 }
    }
}

Push-Location -LiteralPath $projectRoot
try {
    & py -3.13 $publisher @args
    $publishExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
    if ($interactive) {
        Read-Host "请保存上方产物目录和结果，按 Enter 关闭" | Out-Null
    }
}

exit $publishExitCode
