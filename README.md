# WorkTrace 工作迹 — Ubuntu 自动工作记录与智能总结助手

打开软件即可在后台静默记录你**具体干了什么工作**（不仅是用了什么软件，更能理解你在写/改什么代码、跑了什么命令、解决了什么问题），并自动生成 **日报 / 周报 / 月报**。

## 核心能力（v1.1 深度工作内容感知）

1. **Git 提交 Diff + 未提交代码改动快照（默认开启）**
   - 不仅读取 Git commit 标题，还会提取每次提交的**修改文件与函数级代码 Diff 摘要**。
   - **未提交工作区快照**：即使写了一整天代码还没 `git commit`，也会定时（以及生成报告前）自动捕获工作区 `git diff` 摘要，知道你在哪个仓库、修改了哪些文件与函数。

2. **VS Code / IDE / 终端上下文结构化解析（默认开启）**
   - 自动从窗口标题解析 **项目名** 与 **正在编辑的文件名**（如 `ros2_lcm_bridge / bridge_node.cpp`），按项目聚合耗时与改动。

3. **终端关键命令历史采集（默认开启）**
   - 增量采集 `~/.bash_history` 与 `~/.zsh_history` 中的编译、测试、训练、调试命令（如 `colcon build`、`pytest`、`python train.py`、`ros2 launch`）。
   - 自动过滤敏感密钥（`API_KEY`/`TOKEN`/`PASSWORD` 等）及 `ls`/`cd`/`clear` 等无意义噪音。
   - *小提示*：Bash 默认在关闭终端时写入 `.bash_history`。如需每条命令实时同步，可在 `~/.bashrc` 中加入一行：`PROMPT_COMMAND="history -a; $PROMPT_COMMAND"`。

4. **可选：定时屏幕视觉理解（适合浏览器调研 / 报错排查 / 仿真软件等非代码场景）**
   - 在「偏好设置」中一键开启后，定时截屏（画面无变化或命中隐私黑名单时自动跳过），调用支持视觉理解的大模型（如 Gemini 2.5 Flash、GPT-4o-mini、通义千问 Qwen-VL、本地 Ollama `qwen2.5vl`）用 1~2 句中文提炼“此刻屏幕中具体在做什么任务或排查什么问题”。
   - 默认开启**阅后即焚**（分析完立即删除截屏原图，只留文字摘要）。

5. **日报 / 周报 / 月报智能生成**
   - 综合代码 Diff、未提交改动、编辑文件、终端命令、视觉洞察和手动笔记，回答**“完成了什么功能、修改了哪些模块、排查解决了什么问题”**。
   - 支持大模型 AI 总结（DeepSeek / OpenAI / 通义千问 / Gemini / 本地 Ollama）与离线本地统计模板兜底。

6. **GNOME Wayland 原生支持、专注度分析、记忆检索、MCP 与外部推送**
   - **Wayland 原生窗口与空闲采集**：自动接入 `org.gnome.Mutter.IdleMonitor` 空闲检测，并可在「偏好设置」中一键安装轻量 GNOME Shell 45/46+ 扩展实现 Wayland 窗口标题采集。
   - **深度专注分析与语义工作块**：自动统计深度专注时长（≥20 分钟专注块）、专注评分与切窗频率，并将碎片窗口合并为可读的工作时段。
   - **工作记忆全文检索 & AI 问答**：基于本地 SQLite FTS5 全文索引，毫秒级检索历史代码改动、命令、笔记与报告，并支持自然语言提问。
   - **只读本地 MCP Server**：内置零依赖 `python3 -m worktrace.mcp_server`，可供 Antigravity / Cursor / Claude Code 直接查询近期工作上下文。
   - **Obsidian & 飞书/钉钉/企微 Webhook**：支持一键或自动将报告同步至 Obsidian 日记并推送到群机器人。

## 依赖与运行环境

- **系统环境**：推荐 Ubuntu **X11 / Xorg** 桌面环境（Wayland 下窗口焦点/截屏采集受限，但 Git、终端命令与手动笔记仍可正常工作）。需要系统已安装 `xprop`（通常随 `x11-utils` 自带）。
- **Python 依赖**：见 [requirements.txt](requirements.txt)（`PyQt5`、`Pillow`），可通过以下任一方式安装：
  ```bash
  sudo apt install python3-pyqt5 python3-pil x11-utils
  # 或
  pip install -r requirements.txt
  ```

## 快速启动

- **图形方式**：运行 `./install_desktop.sh` 后，在 Ubuntu 应用菜单中搜索 **WorkTrace 工作迹** 点击启动（可右键固定到 Dock）。
- **命令行方式**：
  ```bash
  ./run.sh
  # 或安装桌面快捷方式后直接运行
  worktrace
  ```

## 数据与配置位置

- **配置文件**：`~/.config/worktrace/config.json`（权限 `600`）
- **本地数据库**：`~/.local/share/worktrace/worktrace.db`
- **运行日志**：`~/.local/share/worktrace/worktrace.log`
- **默认导出目录**：`~/Documents/WorkTraceReports/`
- **开机自启项**：`~/.config/autostart/worktrace.desktop`
