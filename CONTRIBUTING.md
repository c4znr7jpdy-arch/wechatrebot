# 个人开发流程

维护者在本地直接修改并推送 `master`，无需创建任务分支或 PR。推送后 GitHub Actions 自动运行全量检查。发布需要单独授权。

## 1. 同步主干

在仓库根目录检查 `git status -sb`。工作区干净且没有无关的本地提交时，运行以下命令。

```powershell
git switch master
git pull --ff-only origin master
```

若工作区有其他任务的改动，保留原状，在独立工作区处理本次任务。若无法快进，先核对双方提交，禁止强推或重置他人的工作。

## 2. 本地自检并直接推送

1. 在本地编辑器或 Codex 中完成改动，运行[定向检查](README.md#开发测试与本地更新)。自动化代理不启动机器人，不在本地跑全量测试。
2. 审阅差异，确认配置、数据兼容性、权限和隐私影响。用 `git add -- <文件路径>` 逐项暂存，检查暂存区只包含本次改动。
3. 在提交信息中写明目标版本与改动。下例中的版本号和说明按本次任务替换。

```powershell
git diff --cached --check
git diff --cached
git commit -m "fix: 1.0.48 修复设置保存后页面跳动"
git fetch origin master
git log --oneline --left-right origin/master...HEAD
```

确认当前分支为 `master`，上面只有 `>` 标记的本次提交，再执行 `git push origin master`。若有 `<` 标记的远端提交，先在最新主干上整合本次改动，再次验证后推送。若推送被拒绝，重新检查远端进度，不要强推。

独立回归用例仍由 `regression-tests` 分支维护。改动测试时先提交并推送该分支，再将新的 `.github/regression-tests.sha` 随产品改动提交到 `master`。

## 3. 检查本次提交

在 [Actions → quality](https://github.com/c4znr7jpdy-arch/wechatrebot/actions/workflows/quality.yml) 核对提交 SHA 和运行结果。每次推送到 `master` 都会触发全量检查，纯文档改动也一样。需要重新验证时，可选择 **Run workflow** 和目标分支，手动运行同一套检查。

管理器、两组管理器浏览器测试、播放器浏览器测试和冻结构建并行运行。`test` 汇总结果，任一计划内任务失败、取消或跳过都不能通过。检查失败时，查看失败任务日志，提交修复或用 `git revert` 撤销有问题的提交，再推送并检查新 SHA。未通过的提交不得发布。

离线启动基准复用 `scripts/benchmark_manager_bootstrap.py`，CI 保存 `manager-bootstrap-performance` 报告。`tests/fixtures/manager_bootstrap_budget.json` 固定合成数据规模，只限制配置读取和状态探测次数；共享 CI 机器上的时间波动不作为失败条件。调整预算前须说明新增工作是否必要，不通过抬高预算掩盖重复读取。它不代表已安装客户端或真实微信的启动耗时。

## 4. 发布与回滚

只有明确要求发布时，才为已通过 `quality` 的 `master` 候选提交打版本标签，并在本地使用 `scripts/publish-github-release.ps1`。签名私钥仅保存在发布机和离线备份中。推送主干不会自动打标签、发布或更新客户端。

发布前按 [AGENTS.md](AGENTS.md) 和[发布核对清单](release/RELEASE-CHECKLIST.md)确认版本、更新类型和回滚目标。全部资产公网校验通过后才切换稳定清单。切换或冒烟失败时恢复上一份签名稳定清单，保留验证和回滚记录。

## 外部贡献

外部贡献者可通过 fork 提交 PR。PR 本身不会触发 `quality`。维护者先审查差异并验证外部改动。手动运行只检查所选仓库分支的代码，不能用 `master` 的结果代替对未合入改动的验证。
