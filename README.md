<p align="center">
  <img src="issue_reader/Lingua.png" alt="Lingua 图标" width="104">
</p>
<h1 align="center">Lingua</h1>
<p align="center"><strong>Beyond Words, Into Worlds</strong></p>

Lingua 是一款 Linux 桌面 EPUB 阅读器，面向希望边读英文原文、边看简体中文译文的读者。打开本机的电子书或杂志，译文会显示在对应原文下方。正文、译文和阅读记录都在本机处理与保存。

## 下载 `.deb` 预发行版

**v0.1.0-beta.3** 通过 GitHub Releases 分发。下载 `lingua-reader_0.1.0-beta3_all.deb` 和 `SHA256SUMS` 到同一目录。测试环境为 Ubuntu 22.04 amd64、WebKitGTK 4.0。[发布页和下载](https://github.com/mubai670/Lingua/releases/tag/v0.1.0-beta.3)

如果之前通过源码安装过 Lingua，请先按指南卸载原有用户级程序，保留阅读数据和模型。[`.deb` 安装与切换指南](docs/deb-release.md)

```sh
sha256sum --strict --check SHA256SUMS && sudo apt install ./lingua-reader_0.1.0-beta3_all.deb
```

安装成功后，从桌面应用菜单启动 **Lingua**，或运行 `/usr/bin/lingua`。翻译模型需另行配置。[翻译引擎配置](docs/translation-engines.md)

![Lingua 阅读界面，含多标签、双语目录和双栏分页](docs/screenshots/reading.png)

截图里的 *November Review* 和文章内容均为虚构，用于展示阅读界面。[查看欢迎页](docs/screenshots/welcome.png)

## 从源码安装

1. **安装系统依赖。** Lingua 使用 Python 3、GTK 3 和 WebKitGTK。Ubuntu 24.04 提供 WebKitGTK 4.1 的依赖包，整套应用在该版本上尚未经实测。Ubuntu 22.04 已使用 WebKitGTK 4.0 完成运行验证，在下列命令中将 `gir1.2-webkit2-4.1` 换成 `gir1.2-webkit2-4.0` 即可使用该组合。[Ubuntu 22.04 软件包](https://packages.ubuntu.com/jammy/gir1.2-webkit2-4.0) · [Ubuntu 24.04 软件包](https://packages.ubuntu.com/noble/gir1.2-webkit2-4.1)

   ```sh
   sudo apt update
   sudo apt install git python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.1
   ```

2. **获取源码并安装。** 安装脚本将应用复制到当前用户目录，并创建桌面应用菜单入口。运行脚本无需 `sudo`，原有 EPUB 默认打开方式会保留。

   ```sh
   git clone https://github.com/mubai670/Lingua.git
   cd Lingua
   python3 scripts/install.py
   ```

3. **打开 EPUB。** 在桌面应用菜单启动 **Lingua**，点 **打开 EPUB** 并选择一个或多个文件。只读原文时可关闭工具栏上的**自动翻译**。需要英译中时，先单独获取模型并配置本地翻译引擎，再在工具栏选用对应引擎。[翻译引擎配置](docs/translation-engines.md)

也可以在源码目录直接运行，命令行可选传入一个或多个 EPUB 路径。

```sh
/usr/bin/python3 issue_reader/app.py
/usr/bin/python3 issue_reader/app.py "./一本书.epub" "./另一本书.epub"
```

当前发布面向 Linux 桌面，支持本机未加密且含可解析正文的 EPUB。MOBI 和 PDF 请先转换为带文本的 EPUB。

## 阅读与翻译

- **多标签与阅读进度。** 多本书可以同时打开。切书会保存各自的文章位置，重启会恢复仍在原位置的标签和阅读进度。有可用封面的书可从目录顶部进入封面，再开始或继续阅读。
- **双语目录。** 栏目和文章可显示双语标题。栏目可逐个或全部展开、折叠，文章中文标题出现在原文下方。**翻译全部标题**任务可取消和重试，已完成的译文会保留。
- **逐段翻译。** 开启**自动翻译**时，阅读到的段落会进入翻译队列。也可点段落旁的**译成中文**手动翻译。默认引擎是 Hy‑MT2 7B，也可切换到 Argos。
- **失败恢复。** 当前可见正文遇到连接中断、超时等临时错误时，自动翻译最多再尝试两次，间隔为 5 秒、15 秒。重新关闭再开启**自动翻译**可重新尝试失败的标题、副标题和段落。模型输出长串重复字符时会提前停止并提示重启服务。
- **一键重启模型。** 选择 Hy‑MT2 后，点顶部的**重启 Hy‑MT2**，软件会在后台重启本机模型服务，等待就绪，并按当前自动翻译设置继续阅读。异常重复输出提示旁也有重启入口。只有你点击才会重启。
- **重新翻译与版本选择。** 已译段落可以重译。新译文生成后，可以打开对比窗口，决定采用新版还是保留当前译文。采用新译文后，可查看和恢复上一版。结果一致时，界面会提示。
- **单栏滚动、双栏分页和缩放。** 正文支持单栏连续滚动与双栏分页。可拖动分隔线调整目录宽度，分别调整目录字号、正文缩放和封面缩放。目录宽度、字号、正文版式与缩放会记住。

### 快捷键

| 操作 | 快捷键 |
| --- | --- |
| 切换到下一个或上一个标签 | `Ctrl+Tab` / `Ctrl+Shift+Tab` |
| 关闭当前标签 | `Ctrl+W` |
| 双栏模式翻到下一页 | `→`、`Page Down` 或 `空格` |
| 双栏模式翻到上一页 | `←`、`Page Up` 或 `Shift+空格` |
| 调整缩放 | `Ctrl` 加滚轮。在目录区调字号，在正文或封面上缩放该区域。 |
| 调整目录宽度 | 聚焦分隔线后按 `←` / `→`，按住 `Shift` 可加大步长。 |

## 本地存储与迁移

- **数据库。** 默认文件是 `~/.local/state/issue-reader/reader.sqlite3`。如果设置了 `XDG_STATE_HOME`，则在该目录下的 `issue-reader` 中保存。数据库包含译文、候选与上一版、阅读记录和设置。EPUB 文件仍在原来的目录中。
- **更改位置。** 用工具栏的**存储位置 → 更改位置**选择新目录。Lingua 验证迁移后的数据，切换到新位置，再清理原数据库。成功清理后只保留目标数据库，应用不会另留备份。已有同名数据库或日志的目标会被拒绝，清理异常时界面会提示。
- **译文复用。** 缓存键由模型标识、缓存版本和原文生成。栏目标题使用独立标识。同一模型和缓存版本下，相同的原文可跨书复用，包括选定译文及其版本。切换引擎使用对应模型的缓存。
- **文件移动或改名。** 阅读进度和标签按 EPUB 的绝对路径关联。移动或改名后的文件会建立新的路径记录，将文件放回原路径可恢复旧进度。原文相同的译文仍可复用。

存储位置指针保存在 `~/.config/issue-reader/storage.json`（遵循 `XDG_CONFIG_HOME`）。迁移到新电脑时，先关闭 Lingua，再复制 EPUB 和 `reader.sqlite3`。首次启动前可把数据库放入默认数据目录；若要沿用自定义目录，也需调整新电脑上的位置指针。应用内部沿用 `issue-reader` 目录名，以兼容已有安装。

## 更新、卸载与常见问题

使用 `.deb` 安装的用户可按系统软件包流程更新或卸载。[`.deb` 更新与卸载](docs/deb-release.md#更新与卸载)

更新源码后重新运行安装脚本即可，翻译数据库和模型会保留：

```sh
git pull
python3 scripts/install.py
```

卸载只移除程序和启动入口，保留译文、阅读记录、设置与模型：

```sh
python3 scripts/install.py --uninstall
```

**无法启动，提示缺少 `gi` 或 `WebKit2`？** 从源码安装时使用系统的 `/usr/bin/python3`，并参照[从源码安装](#从源码安装)中的系统依赖。Conda 或普通虚拟环境通常无法直接加载系统的 GI 模块。可执行 `/usr/bin/python3 scripts/install.py --check` 检查依赖。

**打开书后没有译文？** 阅读器与模型分开安装。先完成[引擎配置](docs/translation-engines.md)，再选择对应引擎。已有缓存可以直接阅读，尚未翻译的部分需要模型可用。

**服务在运行，却一直翻译失败？** 健康检查只能确认服务可连接。若提示模型输出异常的重复内容，请点顶部的**重启 Hy‑MT2**，或错误提示旁的重启按钮。待显示就绪后，已开启的自动翻译会继续；关闭自动翻译时仍可手动点段落翻译。已保存译文会保留。[失败恢复与排查](docs/translation-engines.md#失败恢复与排查)

**为什么关闭自动翻译后，模型仍可能启动？** 该开关控制正文自动翻译。未缓存的新栏目名仍会请求翻译；点击翻译或重新翻译也会调用引擎。关闭 Lingua 后，独立的 Hy-MT2 服务会继续运行，可用 `systemctl --user stop hy-mt2.service` 停止。

**翻译是否一定正确？** 模型可能漏译、误译或重复生成相同结果。保留原文和版本对比是为了方便核对，重新翻译不保证提高准确性。

**是否支持 PDF、扫描件、云端模型或跨设备同步？** 当前直接支持 EPUB，没有 PDF/MOBI 导入、OCR、云端 API 引擎或自动同步功能。图片按书中原样显示，不会翻译图上的文字。

## 项目结构与开发

```text
issue_reader/                 GTK 宿主、EPUB 解析、翻译适配、SQLite 存储与阅读界面
scripts/install.py            当前用户安装、依赖检查与卸载
scripts/build-deb.py          构建 .deb 发行包
scripts/setup-argos.py        可选 Argos 模型与依赖安装
packaging/debian/             系统启动命令与桌面入口
examples/hy-mt2.service       可选 Hy-MT2 systemd 用户服务示例
examples/github-actions.yml   可选持续集成配置
docs/deb-release.md           .deb 发布包安装与构建
docs/translation-engines.md   翻译引擎配置说明
tests/                       使用临时文件的自动化测试
```

系统依赖安装好后，在仓库根目录执行：

```sh
/usr/bin/python3 -m unittest discover -s tests -v
/usr/bin/python3 -m compileall -q issue_reader scripts tests
```

测试使用自行生成的 EPUB 和临时 SQLite 数据库，不需要下载翻译模型。图形回归测试还可在独立显示和会话中运行，覆盖真实 GTK/WebKit 界面的失败恢复、有限重试与手动模型重启；翻译引擎和服务重启均使用模拟实现：

```sh
sudo apt install xvfb xauth
dbus-run-session -- xvfb-run -a /usr/bin/python3 -B tests/gui_translation_recovery.py --isolated-display
dbus-run-session -- xvfb-run -a /usr/bin/python3 -B tests/gui_hy_restart.py --isolated-display
```

仓库还附带 [GitHub Actions 配置示例](examples/github-actions.yml)，可复制到 `.github/workflows/checks.yml` 启用持续集成；它会检查 Python 语法、GTK/WebKit 导入及单元测试。通过 OAuth 或个人访问令牌提交工作流文件时，GitHub 还要求相应的工作流写入权限。若遇到问题，欢迎通过 [Issues](https://github.com/mubai670/Lingua/issues) 提供系统版本、复现步骤和错误信息。

仓库包含应用代码、图标、文档和虚构示例截图，不包含期刊文件、个人译文数据库或模型权重。

## 开源协议

本项目采用 [MIT License](LICENSE)。翻译模型和第三方依赖遵循各自的许可证。

## 支持 Lingua

如果 Lingua 对你有帮助，欢迎点一个 **⭐ Star**，让更多人发现它。也欢迎提交 Issue、分享使用体验或贡献改进。
