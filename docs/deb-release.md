# Lingua `.deb` 预发行版

`v0.1.0-beta.3` 的包名是 `lingua-reader`，文件名是 `lingua-reader_0.1.0-beta3_all.deb`。它通过 GitHub Releases 分发，未收录在 Ubuntu 官方软件源，也没有 PPA。请先下载 `.deb`，再用 APT 安装本地文件。[GitHub 发布页](https://github.com/mubai670/Lingua/releases/tag/v0.1.0-beta.3)

为兼容 GitHub 下载文件名，文件名使用 `0.1.0-beta3`；包内 Debian 版本仍为 `0.1.0~beta3`，确保测试版排在正式版之前。

## 从源码安装切换到 `.deb`

如果曾运行 `scripts/install.py` 安装 Lingua，请先正常退出旧窗口。用户级桌面入口与系统入口使用相同的 ID，桌面会优先使用用户级入口。用户目录里的 `lingua` 命令也可能优先于 `/usr/bin/lingua`。仍在运行的旧进程可能接收新启动命令。

在原来安装 Lingua 的同一用户下，沿用当时的 `XDG_DATA_HOME` 设置，然后在源码仓库根目录运行以下命令。用普通用户直接运行即可。

```sh
python3 scripts/install.py --uninstall
```

这一步移除用户级程序与启动入口，保留 EPUB、译文、阅读记录、存储位置设置和模型。下一步安装系统包后，Lingua 会继续使用原有用户数据。

## 下载、校验与安装

1. 从发布页下载两个文件 `lingua-reader_0.1.0-beta3_all.deb` 和 `SHA256SUMS`，放入同一个目录。[下载发布文件](https://github.com/mubai670/Lingua/releases/tag/v0.1.0-beta.3)
2. 在下载目录校验后安装。只有校验成功才会执行安装。

   ```sh
   sha256sum --strict --check SHA256SUMS && sudo apt install ./lingua-reader_0.1.0-beta3_all.deb
   ```

3. 在桌面应用菜单打开 **Lingua**，也可从终端启动。系统程序位于 `/usr/share/lingua/`，启动命令为 `/usr/bin/lingua`。

   ```sh
   /usr/bin/lingua
   ```

软件包包含阅读器和翻译引擎配置工具。模型与用户数据由各用户单独配置和保存。本地引擎指南随包安装在 `/usr/share/doc/lingua-reader/translation-engines.md`，Argos 配置脚本位于 `/usr/share/lingua/tools/setup-argos.py`。[在线引擎指南](translation-engines.md)

## 更新与卸载

更新时正常退出 Lingua，从新版发布页下载并校验对应 `.deb`，再用上面的 APT 安装命令，把文件名替换为新下载的包。阅读记录、译文和模型继续保留在当前用户的数据目录。

移除系统包可运行以下命令。`sudo apt purge lingua-reader` 也只清除系统包及其配置，用户的 EPUB、译文、阅读设置和模型都会保留。

```sh
sudo apt remove lingua-reader
```

## 构建与测试范围

在装有 Python 3 和 `dpkg-deb` 的环境，从发布标签对应的源码构建。无需管理员权限。

```sh
python3 scripts/build-deb.py --output-dir dist --version 0.1.0~beta3
```

输出为 `dist/lingua-reader_0.1.0-beta3_all.deb`。构建脚本默认使用当前 Git 提交的时间作为 `SOURCE_DATE_EPOCH`，也可通过该环境变量指定时间戳。复现包时请使用相同提交、版本、时间戳和打包工具。

自动化测试覆盖 EPUB 解析、存储迁移、模型输出检查、自动翻译失败恢复与软件包构建；同时在隔离环境验证 `dpkg` 安装、重装、从上一测试版升级、移除和清除。已验证环境为 Ubuntu 22.04 amd64、WebKitGTK 4.0。包依赖允许 WebKitGTK 4.1。Ubuntu 24.04 和 WebKitGTK 4.1 尚未经实际运行验证。

图形界面验证使用从 `.deb` 解出的程序、虚构 EPUB 和临时用户目录，覆盖封面显示与缩放、多标签、双栏翻页、阅读进度和数据库迁移，以及手动重启按钮的重复点击、失败提示、缓存保留和响应式布局。重启后成功恢复迁移后的数据库路径、封面状态及原有文章位置。重译、译文版本比较和选择、相同结果提示均使用模拟引擎验证，真实 Hy-MT2 的正常流式翻译另用自行编写的短句验证；不以真实模型制造故障。

本版修复说明见 [v0.1.0-beta.3 更新记录](releases/v0.1.0-beta.3.md)。旧版发行包保留在原发布页。

手动重启按钮还在本机进行一次真实点击验证，确认服务进程更换、界面显示就绪，随后真实 Hy-MT2 正常完成短句翻译。
