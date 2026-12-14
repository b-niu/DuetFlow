# DuetFlow 代码架构

本文档从代码实现层面梳理 DuetFlow 的模块组织、核心类型与数据流。
设计方案与合并规则见同目录 [design.md](design.md)。

---

## 一、模块总览

```
duetflow/
├── cli.py          CLI 入口 + Baseline 读写 + Dry-run 展示
├── cli_scan.py     远端轻量扫描入口（Mac 端被 SSH 调用）
├── config.py       配置加载、IP 扫描、连接历史
├── gui.py          PySide6 图形界面 + 后台线程
├── merge.py        三路合并引擎 + Rescue 模式辅助
├── scanner.py      本地目录扫描 + Hash 计算
├── sftp.py         SSH/SFTP 连接 + 传输 + 远端扫描
└── trash.py        隔离区移动 + 熔断检查 + 过期清理
```

模块依赖方向（上层依赖下层）：

```
gui.py ─┐
        ├──→ cli.py ──→ merge.py
cli.py ─┘      │         │
               │         ├──→ scanner.py
               │         └──→ trash.py
               │
               ├──→ sftp.py ──→ cli_scan.py (远端)
               └──→ config.py
```

核心逻辑模块（scanner / merge / trash）之间互不依赖，只被 cli 和 gui 调用。

---

## 二、核心数据结构

### 2.1 FileManifest（文件清单）

扫描器输出的字典，是全流程流通的基本单元：

```python
{
    "src/main.py": {
        "size": 1024,
        "mtime": 1722000000.0,
        "hash": "a1b2c3d4...",       # xxh64 或 blake2b，前 1 MiB 前缀哈希
        "is_text": True,
    },
    "binaries/app.dll": {
        "size": 204800,
        "mtime": 1722000100.0,
        "hash": "e5f6...|sz:204800",  # 二进制追加总大小
        "is_text": False,
    },
    "locked/report.docx": {
        "status": "SKIPPED_LOCKED",   # 占位：扫描期无法读取
    },
    "weird/name?.txt": {
        "status": "SKIPPED_ILLEGAL_CHAR",
    },
}
```

### 2.2 ActionPlan（合并执行计划）

三路合并的输出，驱动后续 SFTP 传输：

```python
[
    {"action": "WIN_TO_MAC", "path": "docs/guide.md"},
    {"action": "QUARANTINE_MAC", "path": "old/readme.txt"},
    {"action": "CONFLICT",
     "path": "src/core.py",
     "conflict_name": "src/core_conflict_20261214_100000.py",
     "win_mtime": 1722000000.0,
     "mac_mtime": 1722000100.0,
    },
    {"action": "SKIP", "path": "cache/tmp.dat", "reason": "both_same_content"},
]
```

action 取值：

| action | 含义 | 方向 |
|---|---|---|
| `WIN_TO_MAC` | Windows 推送到 Mac | Win → Mac |
| `MAC_TO_WIN` | Mac 拉取到 Windows | Mac → Win |
| `QUARANTINE_WIN` | 隔离 Windows 本地文件 | Win → 隔离区 |
| `QUARANTINE_MAC` | 隔离 Mac 远端文件 | Mac → 隔离区 |
| `CONFLICT` | 双端都改或改删冲突 | 保留两边 |
| `SKIP` | 无需执行 | — |

### 2.3 Baseline（基线快照 v2.0）

持久化于 `baseline.json.gz`，每次同步后刷新：

```json
{
    "version": "2.0",
    "updated_at": "2026-12-14T10:00:00",
    "files": {
        "src/main.py": {
            "size": 1024,
            "mtime": 1722000000.0,
            "hash": "a1b2c3d4...",
            "is_text": true,
            "sides": "wm",
            "win_mtime": 1722000000.0,
            "win_size": 1024,
            "mac_mtime": 1722000005.0,
            "mac_size": 1024
        }
    }
}
```

v2 新增字段：

- `sides`：该文件最近一次同步后两端存在情况 —— `"w"` / `"m"` / `"wm"`。
  是后续判断「删除是否可信」的唯一依据。单端重建基线时强制为 `"w"`，
  防止把「Mac 端从未有过」误判为「Mac 端删除了」。
- `win_mtime` / `win_size` / `mac_mtime` / `mac_size`：两端各自的最新记录。
  下次扫描时用 `project_for_side()` 投影成单侧 prev_manifest，
  避免拿对端的 mtime 来复用本端 hash。

---

## 三、模块详解

### 3.1 scanner.py — 本地目录扫描

**职责**：遍历目录 → 过滤 → 计算哈希 → 输出清单。

**顶层函数**：

| 函数 | 说明 |
|---|---|
| `scan(root, exclude_patterns, text_extensions, progress_callback, cancel_check, prev_manifest)` | 主入口，两阶段：目录遍历 → 并发 hash |
| `_file_hash(filepath, is_text, size)` | 前 1 MiB 前缀 hash，文本做 CRLF 归一化，二进制追加 `|sz:N` |
| `_hash_one_file(full, rel, fname, is_text, stat, prev_manifest)` | 单文件处理，命中 prev_manifest 的 size+mtime 时直接复用 hash |
| `_is_hidden_entry(name)` | 过滤 `.` 开头和 `~$` 开头的临时文件 |
| `_is_excluded(rel_path, exclude_patterns)` | `PurePosixPath.full_match()` 匹配 **/ glob |

**性能策略**：

1. **mtime + size 缓存**：传入 `prev_manifest` 后，未变文件直接复用 hash，跳过 I/O。
2. **前缀 Hash**：只读前 HASH_PREFIX（1 MiB），避免整份大文件。
3. **CRLF 归一化**：文本文件统一替换 `\r\n` → `\n`，跨平台 hash 一致。
4. **并发**：`ThreadPoolExecutor(max_workers=8)` 并行计算 hash。

### 3.2 merge.py — 三路合并引擎

**职责**：对比 win/mac/baseline 三份 manifest → 输出 ActionPlan。

**顶层函数**：

| 函数 | 说明 |
|---|---|
| `three_way_merge(win_manifest, mac_manifest, baseline)` | 核心入口，返回 plan list |
| `find_mac_only_new_files(win_manifest, mac_manifest, baseline)` | Rescue 模式辅助 — 找出 Mac 独有新文件 |
| `_changed(entry, baseline_entry)` | hash 不同即变；基线不存在视为新文件 |
| `_is_skipped(entry)` | `SKIPPED_LOCKED` / `SKIPPED_ILLEGAL_CHAR` 判定 |
| `_same_content(a, b)` | 两端 hash 相同，用于 Case 0 短路 |
| `_both_sides_seen(base_entry)` | `sides == "wm"` 才认为删除可信 |

**判决流程**（按优先级）：

```
  ┌─ 冷启动 (baseline 为空)? ──→ 双向并集 (Case 直接分发)
  │
  ├─ 两侧任一 SKIPPED? ──────────→ SKIP (locked_or_illegal)
  │
  ├─ Case 0: 两端 hash 相同 ─────→ SKIP (both_same_content)
  │                              (基线陈旧时短路，避免误报 CONFLICT)
  ├─ Case 1: 均未变 ─────────────→ SKIP (unchanged)
  ├─ Case 1.5: 双端均删 ─────────→ SKIP (both_deleted)
  ├─ Case 2: Win 改，Mac 未变 ───→ WIN_TO_MAC
  ├─ Case 3: Mac 改，Win 未变 ───→ MAC_TO_WIN
  ├─ Case 4: 双端都改 ───────────→ CONFLICT
  │                              (带 win_mtime/mac_mtime 供 GUI 展示)
  ├─ Case 5/6: 单端删除 ─────────→ sides=="wm" ? QUARANTINE : SKIP(delete_unverified)
  └─ Case 7: 改删冲突 ───────────→ CONFLICT (modified_vs_deleted, 保留修改端)
```

**防误删守卫**（两层）：

1. `_both_sides_seen()` 检查基线 sides 字段，单端重建的基线不传播删除。
2. 执行阶段还有 Circuit Breaker（见 trash.py）。

### 3.3 sftp.py — SSH/SFTP 传输层

**职责**：连接 Mac → 远端扫描 → 文件上传下载 → 远端隔离。

**顶层函数**：

| 函数 | 说明 |
|---|---|
| `connect(resolved, timeout=8)` | TCP 探针 + paramiko，超时强制 shutdown 清理孤儿连接 |
| `remote_scan(ssh, mac_root, exclude, text_extensions, prev_manifest, mac_app_dir)` | 通过 SSH 执行 `python -m duetflow.cli_scan`，返回 manifest JSON |
| `upload(sftp, local_path, remote_path, verify=True)` | `sftp.put(confirm=False)` + 落地大小校验 |
| `download(sftp, remote_path, local_path, verify=True)` | 下载后校验本地大小 |
| `_verify_size(actual, expected, target)` | 大小不一致抛 `OSError` |
| `remote_quarantine(ssh, remote_path, remote_trash_root)` | SSH `mv` 到 `.sync_trash/YYYYMMDD/` |
| `_sftp_makedirs(sftp, remote_dir, known_dirs)` | 递归 mkdir，known_dirs 集合缓存避免重复 RPC |
| `_quote(s)` | shell 单引号转义 |

**远端扫描协议**：

Windows 端通过 SSH 向 Mac 发送：

```bash
cd {mac_app_dir} && uv run python -m duetflow.cli_scan
# stdin: {"root": "...", "exclude": [...], "text_extensions": [...], "prev_manifest_b64": "..."}
# stdout: {"rel/path": {size, mtime, hash, is_text}, ...}
```

`prev_manifest_b64` 是 gzip 压缩后 base64 编码的单侧投影，避免 JSON 体积过大。

### 3.4 trash.py — 隔离区与熔断

**职责**：本地隔离移动 + 熔断检查 + 过期清理。

| 函数 | 说明 |
|---|---|
| `quarantine_local(file_path, win_root, quarantine_days=30)` | `shutil.move` 到 `.sync_trash/YYYYMMDD/`，冲突文件加时间戳 |
| `circuit_breaker_check(action_plan, total_files, max_ratio=0.20, max_count=None)` | 熔断判定：按 Win、Mac 各自文件数检查，整端清空时中止，超过 20% 且超过 5 个时输入总数确认 |
| `purge_expired(win_root, quarantine_days=30)` | 清理超期隔离目录 |

隔离目录布局：

```
.sync_trash/
├── 20261214/
│   ├── old_readme.txt
│   └── legacy_doc_100000.md
└── 20261120/
    └── (超期会被 purge_expired 清理)
```

### 3.5 cli.py — CLI 入口 + Baseline 管理

**职责**：命令行入口、Baseline 读写、分侧投影、Dry-run 表格。

**Baseline 相关**：

| 函数 | 说明 |
|---|---|
| `load_baseline()` | 读取 `baseline.json.gz`，返回 `files` dict |
| `save_baseline(win_manifest, mac_manifest, executed_plan)` | 写入新基线，计算 sides + win_mtime/mac_mtime |
| `reset_baseline_with_local(local_manifest)` | Rescue 模式重置基线，强制 sides="w" |
| `project_for_side(baseline, side)` | 把基线投影成单侧 prev_manifest，缺记录不产出条目 |
| `_side_flags(win_manifest, mac_manifest, executed_plan)` | 同步后端侧存在情况计算 ("w"/"m"/"wm") |

**展示辅助**：

| 函数 | 说明 |
|---|---|
| `print_dry_run(plan, win_manifest, mac_manifest)` | rich 表格打印执行计划 |
| `describe_remark(item)` | 动作备注：冲突展示两端时间，delete_unverified 展示原因 |
| `format_ts(mtime)` | 时间戳格式化 `MM-DD HH:MM` |

**命令行主流程**（`main()`）：

```
1. config.load()         — 加载配置，解析 _resolved
2. cli.load_baseline()   — 读基线（用作分侧缓存）
3. scanner.scan()        — 扫描 Win 本地（用 project_for_side(baseline, "win") 作缓存）
4. sftp.connect()        — 建 SSH 连接到 Mac
5. sftp.remote_scan()    — 扫描 Mac 远端（用 project_for_side(baseline, "mac") 作缓存）
6. merge.three_way_merge() — 合并判决
7. circuit_breaker_check() — 熔断预检
8. print_dry_run()       — 展示计划，等待确认
9. sftp.upload/download/remote_quarantine — 执行
10. cli.save_baseline()  — 刷新基线
```

### 3.6 cli_scan.py — 远端扫描轻量入口

Mac 端被 SSH 调用的极简脚本。从 stdin 读 JSON 参数 → 调 `scanner.scan()` → stdout 输出 JSON。
不做任何合并或传输逻辑，保持最小攻击面。

### 3.7 config.py — 配置与连接

| 函数 | 说明 |
|---|---|
| `load()` | 加载 config.json5 + 自动扫描本机 IP + 注入 `_resolved` 计算字段 |
| `scan_local_ips()` | PySide6 QNetworkInterface → 标准库 socket → 出口探测 三级兜底 |
| `load_connections()` / `save_connections()` | connections.json 连接历史 |
| `save_sync_paths(win_root, mac_root)` | GUI 中改同步路径后回写 config.json5（正则替换保留注释） |
| `save_local_ip(ip)` | state.json 记住上次选定的本机 IP |

`_resolved` 字段是后续所有模块的定位依据：

```python
{
    "local_root":   "...",      # 本机同步根目录
    "remote_root":  "...",      # 对端同步根目录
    "mac_app_dir":  "...",      # Mac 端 DuetFlow 项目路径
    "is_win":       True/False, # 本机平台
    "local_ip":     "...",      # 选定的本机 IP
    "scanned_ips":  [...],      # 全部扫描到的网卡 IP
}
```

---

## 四、GUI 线程架构

gui.py 基于 PySide6，三类后台任务都采用 **QThread 子类 + run() 独立执行** 模式，
避免 QObject.moveToThread 的事件循环残留导致 C++ 闪退。

### 4.1 线程类

| 类 | 模式 | 说明 |
|---|---|---|
| `ConnectionTestThread(QThread)` | `run()` | 独立线程测试 SSH 通断，结果通过 `Signal(bool, str, float)` 回传 |
| `SyncThread(QThread)` | `run()` + `mode=scan/execute` | 扫描阶段算 plan，执行阶段跑传输。`_close_connections()` finally 统一清理 |
| `RescueThread(QThread)` | `run()` + `mode=scan/pull` | Rescue 两阶段：先扫描找 Mac 独有新文件，再下载并重置基线 |

全部保留了 `SyncWorker = SyncThread` / `RescueWorker = RescueThread` 别名用于旧代码兼容。

### 4.2 SyncThread 内部状态

```python
def run(self):
    try:
        if self.do_execute:
            self.execute_plan()
        else:
            self.scan_and_plan()
    except Exception:
        self.done.emit(False, traceback.format_exc())
    finally:
        self._close_connections()   # 无论成功失败都释放 SSH/SFTP
```

### 4.3 信号与主线程交互

所有耗时操作都在 QThread 内执行，通过 Signal 回调主线程：

| Signal | 方向 | 说明 |
|---|---|---|
| `log(str)` | 子 → 主 | 追加一行日志 |
| `progress(int, int, str)` | 子 → 主 | `(current, total, status_msg)` |
| `plan_ready(list)` | 子 → 主 | 扫描阶段产出 ActionPlan |
| `item_status(str, str, str)` | 子 → 主 | `(path, 'RUNNING'|'SUCCESS'|'FAILED', msg)` |
| `done(bool, str)` | 子 → 主 | 结束信号 |
| `stop()` | 主 → 子 | 请求取消（设置 `_cancelled` + `_close_connections()`） |

### 4.4 崩溃防护

- **faulthandler**：gui.py 启动时 `faulthandler.enable(file=crash.log, all_threads=True)`，
  捕获 C/C++ 段错误与硬 abort。
- **threading.excepthook**：捕获后台线程 Python 异常，写入 crash.log。
- **QThread.run() 模式**：线程结束后操作系统级线程自然退出，无事件循环残留。

### 4.5 主窗口 UI 结构

```
MainWindow
├── 顶部: 连接测试区 (IP + User + Port + Key + 测试按钮)
├── 中部:
│   ├── 同步根目录选择 (本地 / 远端)
│   ├── 操作按钮 (开始扫描 / 停止)
│   └── ActionPlan 表格 (QTableWidget)
│       ├── 列: 动作 | 路径 | 备注
│       └── 行高固定 28px，Fixed 模式
├── 底部: 日志区 (QTextEdit, 最多 3000 行)
└── Rescue 面板 (QTabWidget)
    ├── 扫描: 找出 Mac 独有新文件 → 列表勾选
    └── 执行: 下载选中文件 + 重置 baseline
```

---

## 五、完整数据流

```
┌─────────────────────────────────────────────────────────────────────┐
│                      Windows 主控端                                 │
│                                                                     │
│  config.load()                                                      │
│       │                                                             │
│       ├── load_baseline() ──→ baseline.json.gz                      │
│       │       │                                                     │
│       │       ├── project_for_side("win") ──→ local_cache           │
│       │       └── project_for_side("mac") ──→ remote_cache          │
│       │                                                             │
│       ├── scanner.scan(win_root, prev=local_cache)                  │
│       │       │                                                     │
│       │       └── win_manifest ──┐                                 │
│       │                           │                                 │
│       ├── sftp.connect() ────────┼──── paramiko SSH/SFTP           │
│       │       │                   │                                 │
│       │       └── sftp.remote_scan()                                │
│       │               │                                             │
│       │               └── mac_manifest ──┐                          │
│       │                                  │                          │
│       ├── merge.three_way_merge() ←─────┴──── baseline              │
│       │       │                                                     │
│       │       └── action_plan                                       │
│       │                                                             │
│       ├── circuit_breaker_check(action_plan)                        │
│       │                                                             │
│       ├── 用户确认 (GUI 或 CLI prompt)                              │
│       │       │                                                     │
│       │       ├── upload/download (带 _verify_size)                 │
│       │       ├── sftp.remote_quarantine (SSH mv)                  │
│       │       └── trash.quarantine_local (shutil.move)              │
│       │                                                             │
│       ├── cli.save_baseline(win_manifest, mac_manifest, plan)       │
│       │       │                                                     │
│       │       └── baseline.json.gz 更新                             │
│       │                                                             │
│       └── trash.purge_expired() (可选)                              │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  │ SSH/SFTP
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         macOS 被对端                                 │
│                                                                     │
│  ssh windows "cd mac_app_dir && uv run python -m duetflow.cli_scan" │
│       │                                                             │
│       ├── stdin 接收 prev_manifest_b64 (gzip+base64)                │
│       ├── scanner.scan(mac_root, prev=...b64 decode...)            │
│       └── stdout 输出 manifest JSON                                 │
│                                                                     │
│  (执行阶段被动)                                                     │
│  ├── sftp.put 上传文件                                              │
│  ├── sftp.get 下载文件                                              │
│  └── ssh mv 隔离删除文件                                            │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 六、配置文件体系

| 文件 | 格式 | 用途 | 写入方 |
|---|---|---|---|
| `config.example.json5` | JSON5 | 配置模板 | 手动维护 |
| `config.json5` | JSON5 | 运行时主配置 | GUI / CLI |
| `connections.json` | JSON | 连接历史（多套 Mac 主机） | GUI |
| `state.json` | JSON | 本机 IP 记忆 | config.py |
| `baseline.json.gz` | gzip JSON | 同步基线快照 | cli.save_baseline() |
| `.sync_trash/` | 目录 | 隔离区（30 天保留） | trash.py |

`config.json5` 主要字段：

```json5
{
    "sync_paths": { "windows_root": "...", "mac_root": "..." },
    "mac_app_dir": "/Users/xxx/MyGithub/DuetFlow",
    "exclude":    ["**/.git", "**/node_modules", ...],
    "text_extensions": [".py", ".md", ".json", ...],
    "safety":     { "quarantine_days": 30, "circuit_breaker": { "max_ratio": 0.2 } },
    "baseline":   { "authority": "desktop", "file_name": "baseline.json.gz" }
}
```

---

## 七、依赖清单

```toml
dependencies = [
    "paramiko>=3.4.0",     # SSH/SFTP 连接
    "xxhash>=3.4.1",       # 高速 Hash (xxh64)，缺依赖时降级 hashlib.blake2b
    "pyjson5>=1.6.0",      # JSON5 配置解析（支持注释）
    "pillow>=10.0.0",      # 图标生成
    "rich>=13.7.0",        # CLI 表格与日志美化
    "pyside6>=6.7.0",      # GUI + QThread + QNetworkInterface IP 扫描
]
requires-python = ">=3.12"   # PurePosixPath.full_match()
```

---

## 八、测试覆盖

```
tests/
├── test_scanner.py          # 扫描器：排除规则、缓存复用、SKIPPED_LOCKED
├── test_merge.py            # 三路合并：7 个判决分支 + 防误删守卫
├── test_baseline_sides.py   # v2 基线：sides/win_mtime/mac_mtime 写入、project_for_side 投影
├── test_trash.py            # 隔离区移动、熔断判定
└── test_gui_threads.py      # QThread 实例化、UI 控件 Fixed 模式
```

全部通过 `uv run pytest` 执行。
