# 本地翻译引擎

Lingua 支持 Argos 英译中和腾讯 Hy-MT2-7B。任选一种即可在界面顶部的引擎菜单中使用。模型和运行依赖需单独安装。安装后，两种引擎都在本机处理期刊原文，离线可用，无需云端 API 密钥。

## Argos 英译中

Argos 适合希望快速开始阅读的用户。它在 CPU 上运行，使用英译中 1.9 语言包，压缩下载约 67 MiB。默认安装需要联网以下载语言包和 Python 二进制包。 [Argos 官方模型索引](https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json) · [CTranslate2 运行环境](https://opennmt.net/CTranslate2/installation.html)

在 Ubuntu 或 Debian 上，先安装系统 Python 的 venv 支持，再从仓库根目录运行安装脚本。用启动 Lingua 的同一个系统 Python 安装依赖，以便二进制包与解释器版本匹配。

```bash
sudo apt install python3-venv
/usr/bin/python3 scripts/setup-argos.py
```

脚本验证官方语言包的 SHA-256，并翻译一句示例验证安装。Python 依赖安装到用户数据目录，由 Lingua 单独加载。模型和依赖的默认位置如下。有 `XDG_DATA_HOME` 时使用其下的 `issue-reader/`。

```text
~/.local/share/issue-reader/
├── model/translate-en_zh-1_9/
└── python/
```

已有语言包时，可以指定本地 `.argosmodel` 文件。如果还备好了对应 Python 版本及架构的二进制依赖，可同时指定 wheel 目录，完全离线执行安装。 [官方英译中 1.9 语言包](https://argos-net.com/v1/translate-en_zh-1_9.argosmodel)

```bash
# 在联网的同规格机器上准备 Python 依赖
python3 -m pip download --only-binary=:all: \
  -r scripts/requirements-argos.txt -d /path/to/wheels

# 在目标机器上安装
/usr/bin/python3 scripts/setup-argos.py \
  --archive /path/to/translate-en_zh-1_9.argosmodel \
  --wheelhouse /path/to/wheels
```

## Hy-MT2-7B

Hy-MT2-7B 通过本机的 `llama-server` 提供流式翻译。安装支持 `hunyuan-dense` 模型的 llama.cpp，准备 `llama-server`，再下载腾讯发布的 `Hy-MT2-7B-Q4_K_M.gguf`。这一量化文件约 4.62 GB。下面以服务器程序位于 `~/.local/bin/llama-server` 为例。 [llama.cpp 下载](https://github.com/ggml-org/llama.cpp/releases) · [llama.cpp 编译说明](https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md) · [腾讯官方模型文件](https://huggingface.co/tencent/Hy-MT2-7B-GGUF/blob/main/Hy-MT2-7B-Q4_K_M.gguf)

### 手动启动

```bash
model_dir="$HOME/.local/share/hy-mt2-7b/models"
model="$model_dir/Hy-MT2-7B-Q4_K_M.gguf"
mkdir -p "$model_dir"
if [ ! -e "$model" ]; then
  curl --fail --location --output "$model.part" \
    'https://huggingface.co/tencent/Hy-MT2-7B-GGUF/resolve/main/Hy-MT2-7B-Q4_K_M.gguf' &&
    mv -n "$model.part" "$model"
fi

"$HOME/.local/bin/llama-server" \
  --model "$model" --alias hy-mt2-7b --host 127.0.0.1 --port 8089 \
  --ctx-size 4096 --parallel 1 --n-gpu-layers 0 --jinja
```

示例用 CPU 运行。有兼容 GPU 的用户可以按 llama.cpp 的构建说明选择 CUDA、Vulkan 等后端，再根据可用显存调整 `--n-gpu-layers`。Lingua 固定连接 `127.0.0.1:8089`，请求模型别名 `hy-mt2-7b`。请保留这些参数。 [llama.cpp 服务器接口](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)

在另一个终端检查本机服务。载入完成后，健康检查返回 HTTP 200。模型列表中应出现 `hy-mt2-7b`。

```bash
curl --noproxy '*' --fail http://127.0.0.1:8089/health
curl --noproxy '*' --fail http://127.0.0.1:8089/v1/models
```

### 通过 systemd 用户服务按需启动（可选）

先用上面的方式验证，再关闭手动启动的进程，避免端口同时被占用。如果使用不同的模型或可执行文件安装路径，请相应调整示例服务中的 `ExecStart`。下面仅在目标服务文件尚不存在时复制示例。

```bash
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"
cp -n examples/hy-mt2.service "$unit_dir/hy-mt2.service"
systemctl --user daemon-reload
```

选择 Hy-MT2 后，Lingua 在需要生成新译文时会尝试启动已安装的 `hy-mt2.service`。可见正文、未知栏目的名称、手动翻译或重译都可能触发。关掉正文自动翻译后，未知栏目的名称仍可单独触发。系统服务只需安装即可按需启动，这一步不会启用登录自启。

关闭 Lingua 后，模型服务仍可供其他本机程序使用。可在终端查看状态、诊断启动失败，或在不用模型时停止服务。

```bash
systemctl --user status hy-mt2.service
journalctl --user -u hy-mt2.service -n 30
systemctl --user stop hy-mt2.service
```

## 缓存与重新翻译

- 两种引擎各自使用独立缓存。使用已缓存的译文本身不会启动 Hy-MT2。
- 重新翻译会用所选引擎再次生成候选译文。同一输入可能得到相同结果，原译保留至读者选择采用候选。

## 失败恢复与排查

从 `v0.1.0-beta.2` 起，当前可见正文的自动翻译遇到连接中断、超时或服务器暂时不可用时，最多自动重试两次，分别等待 5 秒、15 秒。错误卡片显示等待提示；用尽次数后停止，仍可手动点**重试**。关闭自动翻译、切换文章/标签/引擎、返回封面或退出阅读器会取消等待中的重试。手动翻译、重新翻译与批量标题任务不会按这套策略自动重试。

模型恢复后，可以关闭再开启**自动翻译**，让失败的文章标题、副标题和正文重新进入当前阅读区域的翻译队列。这不会清除已有译文、候选译文或上一版，也不会一次翻译整本书。

若提示“Hy-MT2 返回了异常的重复内容”，模型可能仍显示运行中，健康检查也可能正常，但生成结果已经异常。阅读器会提前终止明显重复的输出；这类错误需要处理模型服务，不会自动反复请求或重启服务。

```sh
systemctl --user restart hy-mt2.service
curl --noproxy '*' --fail http://127.0.0.1:8089/health
```

等待服务返回正常后，点段落的**重试**，或关闭再开启**自动翻译**。上述措施恢复阅读器和模型服务的工作状态；不会修改显卡驱动或处理显卡休眠恢复的底层问题。

## 在阅读器内手动重启 Hy-MT2

从 `v0.1.0-beta.3` 起，选用 Hy‑MT2 后可以点击工具栏的**重启 Hy‑MT2**。异常重复输出的错误提示也提供重启入口。无需打开终端输入命令。

软件在后台执行当前用户的 `hy-mt2.service` 重启，等待新的服务进程启动并通过健康检查，再显示就绪；等待期间按钮禁用，避免重复重启。失败或超时会显示原因，之后可再次点击。仅用户点击会执行重启，翻译报错不会自行重启模型。

重启过程中仍可阅读、切换文章或使用 Argos。就绪后按当前自动翻译开关继续处理当前阅读区域，不会重新提交旧标签的任务。已有译文、候选版本、阅读记录和模型配置保留。被中断的手动翻译或重译可在就绪后重新请求。

重启作用于本机共用的 Hy‑MT2 服务，其他程序正在使用该服务时，其请求也可能中断。本功能要求已安装 `hy-mt2.service`；服务缺失时会提示按上文配置。
