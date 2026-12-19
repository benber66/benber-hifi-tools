# 一起改进 Benber HiFi Tools

我最想听到的是你在哪台设备上听歌、碰到了什么麻烦、希望工具怎么帮你解决。哪怕你完全不会写代码，一条能复现问题的反馈，也可能让很多人少走弯路。

## 有问题或想法，就开 Issue

在 [Issues](https://github.com/benber66/benber-hifi-tools/issues) 里说说你的场景。比如“两个目录各有一首同名的歌，合并时我想知道哪一首来自哪个目录”。有具体例子，我就更容易判断该怎样改。

如果是故障，请尽量写明工具版本、输入格式、输出档位、操作步骤、预期和实际结果。优先用合成音频复现。请隐去用户名、曲名和本机路径，别上传真实音乐、完整日志或个人设置。

## 有实现，欢迎提 Pull Request

小修复和文档改进可以直接提 PR。涉及输出格式、音质策略或批量文件处理的大改动，建议先开 Issue 讨论，免得花了时间才发现方向不同。

1. 阅读[使用与协作许可](COPYRIGHT.md)。Fork 仓库，在自己的分支上修改。为本项目投稿无需预先申请。
2. 尽量一次解决一个问题。说明改动前后的行为，代码变更请附测试方法和结果。涉及输出规格时同步更新说明。可在准备好 FFmpeg 后运行 `.\build.ps1 -Test`。发布前请先更新 `VERSION` 再构建：程序标题的版本号读取自打包时嵌入的 `VERSION` 文件，若先构建、后改 `VERSION`，打包出的标题会显示旧版本号（需重新构建或替换 `_internal/VERSION`）。
3. 向本仓库的 `main` 发起 [Pull Request](https://github.com/benber66/benber-hifi-tools/pulls)。有相关 Issue 就附上链接。请确认你有权提交，并接受许可文件中的贡献条款。
4. 我（@benber66）会审核变更，必要时和你讨论修改，再决定是否合并。**请勿直接向主干推送代码或自行合并。** Issue 用于讨论和跟踪，实际代码改动通过 PR 审核。

## 发布归档路径（维护者）

预编译包与发布产物**不要放在系统临时目录**（如 `%TEMP%`），那里会被系统或清理工具随时清掉。统一归档到项目下的 `release\v<版本号>\`，例如 `release\v1.5.11\`：

- `Benber HiFi Tools\`：完整免安装目录（exe、`_internal`、真实的 `ffmpeg` 目录、使用说明与许可文件）；
- `Benber-HiFi-Tools-<版本>-win-x64.zip`：上传 GitHub Release 的压缩包；
- `release_id.txt`：本次 Release 的 ID，便于后续查询或更新说明。

`release/` 已在 `.gitignore` 忽略，不进版本库；发布包只通过 GitHub Release 分发。发布流程：先更新 `VERSION` → 构建并跑测试 → 打包 zip → 创建/更新 Release 并上传 zip → 把产物归档到 `release\v<版本>\`。

你可以只用工具，也可以只提建议。谢谢你愿意把自己的使用经验带回来。
