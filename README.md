# Benber HiFi Tools

Windows 桌面音频批量转换工具，提供中文界面、多个输入文件或文件夹、任务预览、并行转换和输出校验。

Windows desktop batch converter for FLAC, AAC-LC and DSD. Free to download, build and run. Contributions are welcome via Issues and Pull Requests. See [usage terms](COPYRIGHT.md).

> **版本说明**：当前源码版本为 **1.5.11**（见 `VERSION`），下方“直接下载”的免安装预编译包同为 **1.5.11**，与本页功能描述一致。

## 直接下载（推荐）

为方便直接体验，这里提供 **1.5.11 版** 的免安装预编译包：到
[v1.5.11 Release](https://github.com/benber66/benber-hifi-tools/releases/tag/v1.5.11) 下载
`Benber-HiFi-Tools-1.5.11-win-x64.zip`，解压后双击 `Benber HiFi Tools.exe` 即可使用。
无需安装 Python、FFmpeg 或执行编译。

- 适用于 Windows 11 x64（需系统自带的 .NET Framework 4.x）。
- 请解压**整个文件夹**后运行，不要单独拷出 exe；设置与报告保存在运行目录。
- 压缩包内附 `使用说明.txt`、`第三方组件声明.md`、`COPYRIGHT.md`、`CHANGELOG.md` 与 FFmpeg 的 GPLv3 许可证全文。
- 若浏览器提示下载的是 zip，正常解压即可；如杀毒软件误报，可核对压缩包内的文件与本项目源码。
- 旧版本（如 1.1.0）仍可在 [Releases](https://github.com/benber66/benber-hifi-tools/releases) 页面找到。

想自己构建与改进，请按下方[免费构建和使用](#免费构建和使用)从源码编译。

## 选哪个档位

下表描述**当前源码**的档位（见 `VERSION`），与 1.5.11 预编译包一致。

| 使用场景 | 输出 | 处理方式 |
| --- | --- | --- |
| 保留原有位深，限制采样率 | FLAC，96 / 48 / 44.1 kHz | FLAC 不超过上限时直接复制，高于上限时用 SoXR 重采样。DSD 转为 24 bit PCM |
| 播放设备要求最高 16 bit | FLAC，最高 44.1 kHz / 16 bit | 按需降低采样率和位深，降低位深时使用 TPDF 抖动 |
| 电视盒子或移动设备 | M4A，AAC-LC 128 / 256 / 320 kbps（固定 48 kHz） | 双声道有损压缩。全档使用 FFmpeg 9.1 的 NMR 编码器（`-aac_nmr_speed 0`）+ ABR 码率控制；与 FLAC 共用同一套自动防削波（实测峰值、统一线性衰减、提醒/红色阈值、红色警告表），AAC 另留 0.1 dB 安全余量并对解码重建过冲做迭代修正。有损 Ogg 源若目标码率高于源有效码率（转码只会撑大体积），扫描阶段即改为逐字节复制源文件并保留原格式后缀 |
| 支持 DSF 的播放器 | DSF，DSD64 / DSD128 | 同档 DSF 直接复制，同档未压缩 DFF 重封装，降档转换；低档源遇更高档输出标记为冲突，不做升档 |

支持 FLAC 和双声道未压缩 DSD 音源（DSF / DFF，DSD64、128、256）。Ogg Vorbis / Opus 可用于 AAC 和 DSD 输出。DSD128 双声道每分钟约 85 MB，转换不会恢复源文件已丢失的信息。建议先试转一首，在目标设备上确认兼容性和音量。

## 操作

1. 选择音频源：点“选择…”单选一个文件或文件夹，或点“多选…”混合勾选多个文件和文件夹（Ctrl / Shift 多选），可切换位置继续添加。
2. 选择独立的输出目录。单个源保留子目录层级；多个源默认合并到一个目录，重名曲目会加上编号。若多选的音频源全部是文件夹，输出目录行右侧会出现“保留文件结构”复选框：勾选后每个源文件夹会作为输出目录下的同名子目录，并保留其内部层级与歌词/封面；不勾选则平行合并到输出目录。不同档位建议分开存放。
3. 选择档位，点击“扫描 / 预览”，核对复制、转换、跳过及冲突的数量。更改档位后需要重新预览。AAC 档位提供 128 / 256 / 320 kbps 三个选项，全部固定按 48 kHz 输出（192 kHz 等高解析源为整数倍降采样）。
4. 点击“开始优化”。DSD 默认 8 个并行任务，其他档位默认 16 个。磁盘繁忙时可调低。暂停后、点击“继续”之前可以重新选择并行任务数，继续时按新数量处理剩余文件。FLAC 档位可设置压缩级别 0～12（默认 12，只影响编码耗时和文件大小，不影响音质）；若输入超出范围的值，预览前会明确提示并在输入框失焦/回车时自动纠正到 0～12，加载到非法历史设置时也会回退为 12。取消后已完成的文件保留。“自动防削波”及提醒/红色阈值对 FLAC 与 AAC 档共用：先测量 SoXR 重采样后的峰值，必要时整曲线性衰减；AAC 编码后还会完整解码检查峰值，若仍超过 -0.1 dB 目标上限（为有损重建与不同解码器留的安全余量）则再衰减并重编码，直到解码峰值不超过该上限。衰减量达到提醒/红色阈值时分别以黄色/红色警示，红色警告同时列入下方警告表。关闭该选项对 AAC 会跳过峰值测量与重编码（更快，但解码后可能超过 0 dBFS）；对 FLAC 若关闭后遇到超界会拒绝发布。
5. 检查失败清单和警告。保留输出目录的 `.flac-optimizer-index.json`，下次可识别已完成且匹配的文件。遇到冲突先核对已有文件，避免误删。

## 免费构建和使用（可选）

直接下载已经编译好，只有想自行构建或修改源码时才需要本节。

在 Windows 11 x64 安装带 Tk 的 Python 3.10 x64、Python Launcher，并确认系统提供 .NET Framework 64 位 C# 编译器。用 PowerShell 进入项目根目录。

```powershell
.\download_ffmpeg.ps1
.\build.ps1 -Test
```

下载脚本校验指定 FFmpeg 完整版的 SHA-256。也可以跳过下载，自行准备带 libsoxr 的 FFmpeg，将 ffmpeg.exe 和 ffprobe.exe 放入项目的 ffmpeg 目录。构建脚本创建 .venv、安装依赖、编译编码器、打包并测试。报告在 `build/packaged-tests.json`。

运行 `dist/Benber HiFi Tools/Benber HiFi Tools.exe`，须保留整个应用目录。dist 是临时构建目录，下一次构建会重建它。长期使用请先把整个应用目录复制到可写的独立位置，设置和报告保存在运行目录。源码调试可在完成构建后运行 `run.cmd`。

## 欢迎一起改进

我希望这款自己每天都能用到的工具，也能帮你把喜欢的音乐带到不同设备上。大家都可以免费构建和使用。遇到麻烦，欢迎[开 Issue](https://github.com/benber66/benber-hifi-tools/issues)。有了实现，也欢迎直接[提 Pull Request](https://github.com/benber66/benber-hifi-tools/pulls)。

外部改动由我（@benber66）审核并决定是否合并，请勿直接向主干推送。为本项目贡献可以修改和测试代码。将代码用于其他项目、另行发布或分发，需要事先取得书面许可。

[使用与协作许可](COPYRIGHT.md) · [贡献指南](CONTRIBUTING.md) · [版本记录](CHANGELOG.md)
