# Benber HiFi Tools

Windows 桌面音频批量转换工具，提供中文界面、多个输入目录、任务预览、并行转换和输出校验。

Windows desktop batch converter for FLAC, AAC-LC and DSD. Free to build and run. Contributions are welcome via Issues and Pull Requests. See [usage terms](COPYRIGHT.md).

## 选哪个档位

| 使用场景 | 输出 | 处理方式 |
| --- | --- | --- |
| 保留原有位深，限制采样率 | FLAC，96 / 48 / 44.1 kHz | FLAC 不超过上限时直接复制，高于上限时用 SoXR 重采样。DSD 转为 24 bit PCM |
| 播放设备要求最高 16 bit | FLAC，最高 44.1 kHz / 16 bit | 按需降低采样率和位深，降低位深时使用 TPDF 抖动 |
| 电视盒子或移动设备 | M4A，AAC-LC 128 / 256 kbps | 44.1 kHz 双声道，属于有损压缩 |
| 支持 DSF 的播放器 | DSF，DSD64 / DSD128 | 同档 DSF 直接复制，同档未压缩 DFF 重封装，其他情况转换 |

支持 FLAC 和双声道未压缩 DSD 音源（DSF / DFF，DSD64、128、256）。Ogg Vorbis / Opus 可用于 AAC 和 DSD 输出。DSD128 双声道每分钟约 85 MB，转换不会恢复源文件已丢失的信息。建议先试转一首，在目标设备上确认兼容性和音量。

## 操作

1. 选择音频源目录。按 Ctrl 或 Shift 选多个文件夹，可切换位置继续添加。
2. 选择独立的输出目录。单个源保留子目录层级，多个源合并到一个目录，重名曲目会加上编号。不同档位建议分开存放。
3. 选择档位，点击“扫描 / 预览”，核对复制、转换、跳过及冲突的数量。更改档位后需要重新预览。
4. 点击“开始优化”。DSD 默认 8 个并行任务，其他档位默认 16 个。磁盘繁忙时可调低。取消后已完成的文件保留。
5. 检查失败清单和警告。保留输出目录的 `.flac-optimizer-index.json`，下次可识别已完成且匹配的文件。遇到冲突先核对已有文件，避免误删。

## 免费构建和使用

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
