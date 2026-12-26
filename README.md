# OpenDisk 1.1.2

Windows 优先的磁盘与原始镜像浏览器。Python 3.13，wxPython 界面，工作线程通过 wx.CallAfter 返回结果。当前不提供物理盘写入、分区修改、挂载、提权或修复功能。

OpenDisk 自有代码采用 [GNU GPL 第 3 版](LICENSE)（`GPL-3.0-only`）。[第三方组件及许可说明](#来源和许可)

## 文件系统开源后端

- [pyfatfs 1.1.0](https://github.com/nathanhi/pyfatfs) 提供 FAT 引导字段、目录项结构、8.3 名称和长文件名解码与校验和。OpenDisk 保留原始目录遍历、删除记录、偏移、范围和循环检查。
- [pytsk3 20261210](https://github.com/py4n6/pytsk) 通过 The Sleuth Kit 读取 FAT16/32 非空文件前缀。使用已打开的只读卷切片，不直接传入设备名。删除记录仍只允许预览标记为空闲的首簇。预览结果 engine 字段标明读取引擎。
- dissect.util 3.24 的 RangeStream 与 RunlistStream 负责 NTFS 的 MFT 跨段读取、非驻留文件前缀和 exFAT 文件前缀。预览结果的 engine 字段标识内容来源。驻留文件仍从 MFT 记录直接取值。
- dissect.ntfs 3.16 解析卷头、MFT 记录及更新序列、属性头、文件名和数据段。驻留内容的 engine 为 dissect.ntfs。OpenDisk 限制属性范围、核对父引用、数据段边界和重叠，并按无符号长度解释簇数。
- dissect.fat 3.13 解析 exFAT 卷头、文件、数据流和位图目录项。为保留删除记录和原始偏移，OpenDisk 自行限量遍历目录、验证校验和、拼接跨目录项的 UTF-16 名称、检查簇链循环和分配状态。便携包附带上述依赖及 dissect.cstruct 的许可文件。

## 主界面

![OpenDisk 主窗口（模拟磁盘数据）](docs/interface.png)

上方分区图按磁盘字节位置排序。点击左侧箭头切换已列出的磁盘或镜像。单击分区会同步更新设备树、参数表和扇区起点，重复单击当前分区保留已有索引。小分区会适当放宽，悬停可查看精确范围。左右键选择相邻区域，回车执行双击操作。

- 上缘颜色表示类型，NTFS 为棕色，FAT32 为蓝色。逻辑分区有网格，粉色边框表示当前选择。已确认布局中的普通空隙用灰色，扩展分区内的空隙用绿色。只取得部分映射时，间隙显示为「未映射」。未取得物理盘映射的盘符作为逻辑卷单列。
- 分区下半部左侧深蓝表示已用，右侧浅蓝表示可用。分界按卷的已用字节数占卷容量的比例绘制，两侧均可选择同一分区。悬停查看卷容量、已用比例与可用空间。颜色只反映用量，不表示数据的实际位置。卷统计缺失或相互矛盾时显示整块灰蓝色，悬停提示使用率未知。绘制只用已有卷信息，不为普通镜像额外扫描分配表。
- 打开普通镜像时，最多为前 256 个分区各读取 512 B 卷头。带问号的文件系统只表示卷头线索，浏览文件仍按已有后端验证。未分区与数据可恢复性无必然关系。
- 双击镜像分区浏览文件。双击镜像空隙打开查找丢失分区，选中空隙后工具栏的查找分区和深度扫描也会预填该区域。右击分区或间隙可定位首末扇区，或按该段范围打开只读检查。扫描使用原始字节范围，核对后再点击开始。单击分区图左侧的磁盘类型或设备树中的磁盘名称可回到整盘。
- 交互参考 [DiskGenius 主界面说明](https://www.diskgenius.cn/help/interface.php)。仅提供当前支持的只读操作。CLI 和 MCP 沿用原有分区序号与字节范围参数，图形选中状态不改变其他进程的授权范围。

## 启动

Windows x64 用户双击 `dist\OpenDisk.exe`。将同目录的 `OpenDisk-MCP.exe` 一起复制到目标电脑即可提供 AI 接口。两个程序独立打包，不依赖项目虚拟环境。smartctl 和设备数据库已内置，TestDisk 和 PhotoRec 仍需单独安装。旧版 OpenDisk.cmd 仅用于从源码开发调试。

## 文件特征深度扫描

打开普通 RAW 镜像，点击「深度扫描」或按 Ctrl+D。适合目录项缺失时查找连续的单幅 JPEG、PNG。范围按原始镜像的字节位置计算，包含起点、不含终点，无需按扇区对齐。向导和专业模式的目录查询仍使用原有索引。此入口不使用文件名、扩展名或分配表，不启动 PhotoRec。

1. 核对范围、每批读取预算与条数，点击「从头扫描」。默认读取最多 8 MiB，允许 512 B–64 MiB。每批默认 25 项，最多 100 项。进度表示本批实际读取字节，达到读取上限后仍可能在解码。
2. 核对签名起点、结构、连续长度、解码、重叠及限制原因。PNG 按块长度、类型、CRC 和 IEND 定界。JPEG 检查段长、帧和扫描标记、熵编码转义及 EOI，跳过 APP 内嵌数据。对取得闭合边界的输入复用隔离式 Pillow 完整像素解码。
3. 如需另存，先处理本批勾选，再续扫。仅无重叠且结构和完整解码均通过的候选允许预检。程序按起点生成文件名，不推断原始文件名、目录、删除或分配状态。预检重读候选、核对摘要及目标目录，明确确认后只新建文件，沿用原导出的防覆盖流程。
4. 「停止并保留进度」会等待当前读取或解码退出。继续时保留原始起止范围，使用「使用检查点继续」。跨进程时先复制检查点文本，重新打开同一镜像并填回原始范围，再粘贴。只保留当前批的结果，检查点不包含历史清单、文件内容或写入授权。

### 结果和预算

| 字段 | 含义 |
| --- | --- |
| `status=signature` | 只有签名，已发现结构异常 |
| `partial` / `unknown` | 到达用户指定范围末尾仍不完整，或结构超出支持范围及检查上限 |
| `structure` | 连续结构通过，但像素尚未验证，例如超过像素预算或解码超时 |
| `decode_failed` / `decoded` | 完整解码失败或预算内完整像素解码通过。即使通过也无法确认原文件身份及原始内容 |
| `overlap` / `exportable` | 在范围内发现嵌套签名或起点落入先前的闭合候选时标记重叠。按保守规则禁止另存，可能包含内嵌缩略图 |
| `pending` | 本批剩余字节不足以确定候选边界，尚未计入结果。检查点保留该起点。若 `stop_reason=increase_budget`，请调高预算后再继续 |

扫描每批最多查看 16 MiB 的候选结构窗口，含重复探测的内存字节。每个候选最多检查 65,536 个标记或块，每批最多尝试 4 次解码。单幅上限为 4 MiB、1600 万像素、任一边 16,384 px、8 秒。字节预算统计扫描中的源读取，包含探测。另存预检和提交单独重新读取已选数据。离开检查范围、超过预算、分片或损坏都可能导致漏检。不会自动拼接分片。

检查点为 200 个十六进制字符，记录版本、扫描范围、首个未处理位置、跨批重叠边界及来源摘要。摘要绑定规范路径、文件身份、大小、修改与变更时间、扇区大小。Windows 查询普通文件句柄的 ChangeTime。检查点校验和用于发现误改，不提供签发者认证，也不等于全镜像内容哈希。只使用自己生成的检查点。来源不符时应丢弃检查点并重新开始。

### CLI 与 MCP

以下命令以 8 MiB 镜像为例。请按实际大小调整范围。直接调用 CLI 不解析范围外的分区表，检查点默认使用 512 B 扇区，若其他入口选用 4096 B 请传 `--sector 4096`。

```powershell
$scan = @('deep-scan', '.\sample.img', '--start', '0', '--end', '8388608', '--max-bytes', '1048576')
$page = python -m opendisk @scan --progress | ConvertFrom-Json
$page.candidates
if ($page.checkpoint) {
    python -m opendisk deep-scan .\sample.img --start 0 --end 8388608 --checkpoint $page.checkpoint
}
```

Ctrl+C 请求停止，退出码 130，输出包含已完成结果和检查点。请使用 `checkpoint` 续扫，不要把 `next_offset` 当作新范围起点。另存时重放该批的起始参数及原先传入的检查点，附加 `--entries` 和候选起点列表。传入 `--destination` 执行目标预检。复核 `export.items` 后，用相同参数和 `--confirm` 传入 `export.confirmation` 执行。

MCP 的 `deep_scan` 仅接受已授权的 `source_id`、`start`、`end`、可选的 `max_bytes`、`limit` 和 `checkpoint`。只返回结构化证据，不接收目标或执行授权。若客户端取消整个请求而收不到响应，使用上一个已收到的检查点重试。若尚未收到检查点，重跑首批。

## 恢复向导

打开一份普通 RAW 镜像，点击工具栏「恢复向导」或按 Ctrl+R。主窗口仍是专业模式，PhotoRec 保留独立入口。向导不启动外部恢复程序，也不访问实体盘。

| 场景 | 从哪里开始 | 如何解读结果 |
| --- | --- | --- |
| 误删文件 `deleted` | 选择镜像中的分区或纯卷 | 仅列有删除标记的普通文件。空闲簇不能证明内容仍在。FAT 删除记录仅核对首簇 |
| 丢失分区 `lost` | 明确搜索起点和排他终点，按镜像扇区对齐起点，核对读取预算，选中允许浏览的卷 | 单批最多 64 MiB、100 个命中。仅签名、已有分区及冲突项不能打开。候选卷保持未确认状态，偏移按原镜像计算 |
| 目录损坏 `damaged` | 选择还能解析的卷，先找 NTFS 父目录无法关联的文件 | 「含已关联文件」扩大范围。未发现未关联文件，或文件系统不支持这项判断时，显示全部可解析文件并说明原因。不能重建损坏的目录或原路径 |

文件页支持路径筛选、跨页勾选和双击预览。修改筛选后需重新勾选。默认每页 25 个文件，CLI 和 MCP 允许 1–100 个。预览按文件内偏移读取默认流，每次 1–4096 B，起点不超过 64 MiB。不能安全读取时会说明原因。清单逐项复核来源、映射、占用、大小和可读内容，最多 100 项、64 MiB。预览和清单都不写入，结果不能证明原文件已恢复。

在文件页或清单页点击「专业模式」可带着本次索引、条件和勾选继续查看数据段、图片或备用流。关闭向导会释放向导新建的临时索引，原先打开的索引仍可使用。取消读取会丢弃本次未完成的结果。另存仅在本机 GUI 或 CLI 另行核对目标并明确确认后执行，沿用不覆盖规则。

### 命令行

以下示例的范围和偏移仅用于说明参数。实际操作时用自己的镜像大小、`discovery.candidates[].offset` 和 `listing.files[].entry_offset` 替换。记录偏移与文件内偏移均以字节计。

```powershell
python -m opendisk wizard deleted .\volume.img --progress
python -m opendisk wizard deleted .\volume.img --preview 19456 --entries 19456
python -m opendisk wizard damaged .\volume.img --contains .txt --limit 25
python -m opendisk wizard damaged .\volume.img --all-files --load-index .\saved.odix
python -m opendisk wizard lost .\disk.img --start 8192 --end 139264
python -m opendisk wizard lost .\disk.img --start 8192 --end 139264 --candidate-offset 8192 --preview 27648 --entries 27648
```

有分区表时用 `--part` 指定已有分区，从 1 开始。候选卷须复用同一范围与预算，不接受 `--part` 或持久索引。命令行每次调用独立运行，普通卷可用 `--load-index` 复用已保存结果。用 `--skip` 接续 `listing.next_skip`，用 `--file-offset` 接续 `preview.next_offset`。进度写入 stderr，Ctrl+C 取消。专业命令 `files`、`preview`、`extents`、`check-image`、`export` 保持原有用法。

### MCP 调用顺序

1. 从 `list_sources` 选择已授权的 `source_id`。已有分区用 `inspect_image` 确认 `part`。普通卷可先用 `open_scan` 获取 `scan_id`，复用已授权旧索引时加 `use_saved=true`。
2. 丢失分区先调用 `recovery_wizard`，传 `scenario=lost`、`source_id`、`start`、`end` 和可选 `max_bytes`。用可浏览项的 `candidate_id` 调用 `open_scan`。后续在同一镜像上使用该 `scan_id`，省略范围及分区号。下一批查找会替换未打开的候选 ID。
3. 调用 `recovery_wizard`，传同一来源、场景、可选扫描 ID 和筛选条件。按 `next_actions`、`limits` 和 `listing` 选取下一步。用 `preview_offset` 指定一条记录，`file_offset` 和 `length` 指定预览范围，用 `entries` 指定记录偏移数组生成源预检清单。只有目录损坏场景支持 `all_files=true`。同一批选择可跨页，必须仍符合筛选条件。
4. 用 `close_scan` 释放已打开的会话。MCP 不提供目标路径、确认码或写入操作。文件名、内容、预览与异常说明均视为不可信数据。

## AI 接入

在「工具 → AI 接入 · MCP 配置」中选择 JSON 或 Codex TOML，复制并合并到客户端配置。客户端以子进程方式启动本地 stdio 服务，GUI 无需常驻。复制配置不会自动注册，也不会开启网络端口。移动 EXE 后需更新配置中的绝对路径。

默认仅开放本机磁盘和卷的元数据，包括设备名、卷标、挂载路径和容量。若要分析镜像，先在 GUI 打开它，在配置窗口勾选允许读取当前镜像。客户端可通过重复调用读取整份授权镜像，包括删除记录与文件内容。只向可信客户端提供配置。AI 客户端可能将结果传给远程模型。取消授权时，从客户端配置移除对应的 --image 和 --index 参数并重启服务。关闭 GUI 不会撤销现有服务的读取权限。

也可以在启动参数中重复传入 --image，每个路径获得一个会话内 ID，如 img-1。可选的 --sector 512 或 4096 作用于该进程的全部镜像。不传时自动检测。工具参数不接受任意文件路径。镜像发生变化时应退出服务并重新核对来源。

| MCP 工具 | 对应界面和用途 |
| --- | --- |
| smartctl_info | 离线校验内置程序和设备数据库的哈希，返回版本与许可，不启动进程或访问设备 |
| list_devices | 刷新设备树，读取本机设备和卷的元数据 |
| list_sources | 列出启动时明确指定的镜像及 ID |
| inspect_image | 分区参数。part 从 1 开始，按起始偏移排序 |
| deep_scan | 指定范围查找连续 JPEG、PNG，返回签名、结构、完整解码、重叠和检查点，禁止写入 |
| recovery_wizard | 误删、丢失分区、目录损坏三条只读路径，返回下一步、参数上限、记录、预览和源预检清单 |
| read_sector | 扇区浏览。lba 从 0 开始 |
| search_hex | 搜索扇区。每次最多 64 MiB，未命中时可用 next_start 继续 |
| preflight_export | 核对所选普通文件的映射、字节数和可读性，仅预检，禁止写入 |
| find_volumes | 在明确的字节范围查找候选卷，返回进度、受限探测依据和可浏览项 ID |
| open_scan | 在已授权镜像内扫描目录，或用 use_saved 加载预先授权的索引，返回 scan_id、范围、记录总数和异常统计 |
| list_files | 浏览目录树、组合条件查询和稳定排序。可带 scan_id 复用目录。使用 next_skip 分页，每页最多 100 条。纯卷省略 part |
| close_scan | 释放指定 scan_id 的内存结果，不删除已保存的文件 |
| file_extents | 查询普通文件或 NTFS 备用流的数据段。可按 file_offset 定位字节，按 next_skip 分页，每页 1–100 段，支持绑定 scan_id |
| list_streams | 列出 NTFS 普通文件基础记录中的命名数据流，按 next_skip 翻页，每页 1–100 条 |
| preview_file | 传入同一分区和 entry_offset，可选 stream_id，按 file_offset 每页预览最多 4096 字节 |
| check_image | 检查单幅 JPEG 或 PNG，可选 scan_id 和 stream_id。显式设 thumbnail=true 才返回受限缩略图 |
| check_allocation | 传入删除记录的 entry_offset 和同一分区号，可选 stream_id 指定备用流，核对数据簇占用状态 |

文件名、卷标、内容只作为数据处理。MCP 不提供物理盘扇区读取、写入、导出、外部命令执行或管理员提权。SMART 设备查询、TestDisk 和 PhotoRec 仅在 GUI 和 CLI 提供。

## 从源码运行与构建

首次使用时，在 PowerShell 中克隆仓库并进入项目目录。已有工作副本可直接切换到该目录。

```powershell
git clone https://github.com/Wenbo-Zhong/OpenDisk.git
Set-Location OpenDisk
```

已安装 uv 时运行

```powershell
uv run python -m opendisk
uv run pytest -q
```

没有 uv 时也可以在独立虚拟环境安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install "wxPython>=4.2.2" "mcp>=1.30,<2" "pyfatfs==1.1.0" "pytsk3==20261210" "dissect.util==3.24" "dissect.cstruct==4.7" "dissect.ntfs==3.16" "dissect.fat==3.13" "Pillow==13.0.0" "pyinstaller>=6.14,<7" "pytest>=8"
.\.venv\Scripts\python.exe -m opendisk
.\build.ps1
$env:OPENDISK_MCP_EXE = (Resolve-Path .\dist\OpenDisk-MCP.exe).Path
.\.venv\Scripts\python.exe -m pytest -q
Remove-Item Env:OPENDISK_MCP_EXE
```

使用项目虚拟环境运行以下命令。以下示例中的镜像路径需换成本地文件。输出中的 offset 和 size 均以字节计。

```powershell
python -m opendisk list
python -m opendisk image .\disk.img
python -m opendisk image .\disk.img --sector 4096 --lba 1
python -m opendisk search .\disk.img "45 46 49 20 50 41 52 54" --start 0
python -m opendisk files .\disk.img --part 1 --deleted --contains ".txt" --min-size 128
python -m opendisk files .\volume.img --limit 100
python -m pytest -q -rs
```

## 所选文件另存与批量预检

从普通 RAW 镜像的目录或未确认候选卷中选择记录。仅支持 FAT16/32、exFAT 和 NTFS 普通文件的默认流，按名称平铺到已存在的独立本地目录。不会创建目录树、恢复备用流、复制权限或启动外部查看器。源始终只读。目标目录与镜像所在目录必须分开。建议专用空目录，注意导出的脚本和程序仍是未受信任内容。

### 图形界面

1. 在「浏览文件」的文件名前勾选所需条目。翻页或更改筛选保留勾选。可「清空勾选」，重扫和重新打开索引也会清空。
2. 点击「另存勾选文件」，选择目录并预检。本步只读，查看每项的记录偏移、目标名、删除状态、大小、依据、分配状态和摘要。
3. 核对目标和清单，勾选确认框后点击「确认导出」。只能提交预检通过的文件。可取消，已经提交的文件仍保留。更换目标需重新预检。

### 源码 CLI

以下示例使用合成 NTFS 纯卷。记录偏移来自 `files`，单位为字节。目标目录须事先存在。

```powershell
python -m opendisk export sample.img 19456 26112
python -m opendisk export sample.img 19456 26112 --destination .\selected --progress
python -m opendisk export sample.img 19456 26112 --destination .\selected --confirm <上一条清单的confirmation>
```

省略目标时只核对源。指定目标但不传 `--confirm` 时也只做预检。最后一条命令须将占位符替换为核对过的完整确认码，所选记录及顺序、镜像、目标等参数要保持一致。执行时自动重新预检，源身份、所选数据、映射、目标身份或逐项决策改变会导致确认码不匹配，需复查新清单。可用 `--part` 或 `--load-index`，候选卷使用查找时的范围和 `--candidate-offset`。Ctrl+C 请求取消。执行全部成功返回 0，部分或全部未成功返回 1，取消返回 130。始终检查 JSON 逐项结果。

### MCP

调用 `preflight_export(source_id="img-1", entry_offsets=[19456, 26112])`，可传同一分区的 part 或扫描的 scan_id。候选卷须用已打开的 scan_id 并省略 part。支持进度和取消。MCP 仅预检源，不接受本机目标路径，不签发确认码。此时 `target_checked=false`，`ready` 只说明所选内容在当前镜像中可读。由本机用户在 GUI 或 CLI 核对目标后确认导出。

### 限制和结果含义

- 每批 1–100 项，累计核对文件内容最多 64 MiB，按选择顺序计入预算。目录、数据段和占用检查沿用现有元数据上限。预检按段读完文件并计算 SHA-256。执行按同一映射重新读取，使用 64 KiB 以内的缓冲块，复核占用、内容与范围。原有预览大小和图片解码上限不变。
- 拒绝目录、NTFS 多链接和重解析记录、稀疏或压缩等不受支持的流、缺段、逻辑零尾和未核实的删除范围。FAT 删除记录仅限能完整放进空闲首簇的文件，首字节未知时以 `_deleted_记录偏移_` 替代问号。现存文件即使完整可读也可能缺少分配位图，查看 allocation 字段。
- 不执行索引提供的路径。拒绝路径跳转、备用流语法、保留名、尾随点和空格等不安全名称。批内重名按 Unicode 规范化与大小写折叠检查，同组都跳过。目标目录最多核对 100000 项，遇现有同名项、链接、别名或空间不足时跳过。空间仅按内容字节估算，配额、权限和实际分配开销仍可能导致写入失败。
- 仅在 Windows 本地目录执行。复核路径各级重解析属性及目录身份，保持源只读和目录句柄。以独占新建方式暂存到目标目录，刷出后按原句柄发起禁止替换的重命名。提交瞬间出现同名文件也不会覆盖。不按临时路径删除他人文件。进程被强制终止或清理失败时可能留下 .od- 开头的临时文件。
- `items` 区分 ready、success、skipped、failed 和 not_processed，含 code 与 reason。selected_bytes 仅统计能确定大小的项，unknown_sizes 标示未知项数。exported_bytes 只计已提交项，partial 表示有成功也有未成功项。批次不整体回滚。成功仅说明复制了与预检摘要一致的镜像字节，不能证明原文件已恢复或格式完整。

## 查找丢失分区与只读浏览候选卷

在普通 RAW 镜像上选择「分区 → 查找丢失分区」或工具栏「查找分区」。填入起点、终点和读取预算，确认后开始。列表按字节起点排序，分别显示签名、边界、结构、根目录和状态。选中一行查看具体依据。可随时取消本批，或在达到上限后继续下一批。

- 范围用十进制字节表示，含起点、不含终点。起点按镜像的 512 或 4096 B 扇区对齐，终点不能超过镜像大小。范围应容纳整个待查卷，越界时仅给出原因。不会搜索非对齐的引导记录。
- 单批最多读 64 MiB，预算须为扇区整数倍，最多返回 100 项。读取量按实际载入的缓存页计，包含引导与根目录探测，单卷探测另限 1 MiB。打开镜像时的原有分区表诊断和之后主动发起的目录扫描分别执行。搜索预算不限制卷容量。按 `next_start` 续查时保持原终点。若显示 `probe_budget`，可从该候选起点重试并提高本批预算，单卷上限仍生效。
- 仅命中 55AA 或未知格式时保留为未确认。NTFS、exFAT、FAT16/32 复用原有卷读取器。镜像越界、范围越界、引导异常和根目录探测失败分别记录。与已有分区完全一致时使用原分区入口。与当前分区、本批其他有效结构候选重叠，GPT 主备冲突或侵入 GPT 保留区时，禁用候选浏览。相同的引导前 512 B 标注首次出现位置，彼此独立的卷不合并。在同批已验证主卷的 FAT32 指定备份扇区或 exFAT 第二引导区核对整份副本，匹配时标注备份，不作为独立卷。exFAT 比较跳过校验和不涵盖的卷标志和使用率字段。重叠和重复判断不跨批次，损坏的分区表也可能遗漏布局。
- 仅 `can_browse=true` 可尝试打开，`confirmed` 始终为假。根目录探测通过仍可能遇到损坏的子目录、文件映射或被覆盖的删除记录。请另行核对文件内容。浏览不挂载、不更改分区表和诊断结果。候选使用临时目录索引，不能保存或套用普通分区的 .odix。释放结果后返回原镜像。

### CLI 示例

假设合成镜像大小为 139776 B，命中起点为 8192 B 的候选卷。打开时用相同参数重新验证该批次，文件记录偏移沿用镜像绝对字节位置。

```powershell
python -m opendisk find-volumes lost.img --start 8192 --end 139776 --progress
python -m opendisk files lost.img --start 8192 --end 139776 --candidate-offset 8192 --details
python -m opendisk preview lost.img 27648 --start 8192 --end 139776 --candidate-offset 8192
```

可用 `--max-bytes` 降低读取预算。进度输出到标准错误，Ctrl+C 取消。streams、allocation、extents 和 check-image 同样支持候选参数。不能与 --part、--save-index 或 --load-index 合用。

### MCP 调用顺序

1. 对启动时授权的镜像调用 `find_volumes(source_id="img-1", start=8192, end=139776)`，可选传入 `max_bytes`，支持 MCP 进度和取消。仅可浏览的行有 `candidate_id`。同一来源下次成功查找会替换这批 ID。
2. 调用 `open_scan(source_id="img-1", candidate_id=...)`，省略 part 和 use_saved。打开时复核源文件身份和引导指纹，访问受卷边界限制。
3. 携带相同的 source_id、scan_id 使用 list_files、preview_file、list_streams、check_allocation、file_extents 和 check_image。已打开的目录不受下一批搜索影响。使用 close_scan 释放。

## 扫描一次，多次查询

### 图形界面

1. 打开普通 RAW 镜像。整盘镜像先选中分区，纯卷无需选择。进入「浏览文件」会建立当前卷的内存索引，每页 500 条。
2. 输入路径片段、最小大小（字节）或勾选「仅删除记录」先筛选本页。回车或点击「查询全部」查询整个索引。翻页和筛选均不会重新遍历目录。「重新扫描」才替换这批结果，取消或校验失败时保留原有结果。
3. 点击「保存索引」选择一个新文件，建议使用 `.odix` 后缀。保存范围包括所有已扫描的记录，含未显示项和删除文件名。索引不含预览或文件内容，采用明文存储，请妥善保管。
4. 下次先打开原镜像并选中同一分区，直接用「文件 → 打开目录索引」即可跳过目录扫描。也可以使用「浏览文件」中的「打开索引」。「释放索引」或切换分区会丢弃当前内存结果，已保存文件可在资源管理器中自行删除。

### CLI

```powershell
python -m opendisk files .\disk.img --part 1 --save-index .\disk-p1.odix --limit 25
python -m opendisk files .\disk.img --part 1 --load-index .\disk-p1.odix --skip 25 --limit 25
python -m opendisk files .\disk.img --part 1 --load-index .\disk-p1.odix --deleted --contains .txt --min-size 128
```

默认不落盘。保存与加载选项互斥，保存只新建。筛选参数只影响本次输出。跨进程复用时显式指定索引，输出中 `index` 给出扫描范围、记录数、异常数、加载来源和镜像指纹耗时。旧命令保留原输出结构。

### MCP

GUI 的「工具 → AI 接入」可在允许读取镜像后，再单独勾选允许加载已保存或已打开的目录索引。也可以在服务启动时指定绑定关系。

```powershell
.\dist\OpenDisk-MCP.exe --image .\disk.img --index img-1 1 .\disk-p1.odix
```

- `--index` 后依次为镜像 ID、分区号、索引路径。纯卷在启动参数中用 0，工具调用时省略 `part`。可重复指定不同分区。MCP 工具不接受本机索引路径、SQL 或写文件请求。需要保存时在本机 GUI 或 CLI 完成。
- 先调用 `list_sources` 查看授权。使用 `open_scan(source_id="img-1", part=1)` 新建扫描，或增加 `use_saved=true` 读取该来源的 `saved_indexes` 指定的索引。加载失败不会悄悄重扫。
- 将返回的 `scan_id`、相同的 `source_id` 和分区传给 `list_files`。筛选条件可变，翻页传入上次的 `next_skip`，更改筛选条件时从 0 开始。没有 `scan_id` 的旧调用仍执行独立查询。
- 用完以相同来源、分区和 ID 调用 `close_scan`。同时最多保留 4 个扫描会话，重启后 ID 失效。服务关闭会释放全部内存结果。

### 结果可信度与开销

- `records` 为纳入索引的记录数，`metadata_bytes` 为遍历的 MFT 完整记录字节数或目录读取字节数。`partial` 表示 MFT 扫描范围有限，`invalid` 是跳过的异常项数。`truncated` 和 `next_skip` 描述当前查询分页。保存已提交的结果会保留这些扫描限制，暂不支持中断后断点续扫。
- 同一会话每次查询都核对镜像标识、大小、修改时间、逻辑扇区大小和卷范围。保存时还复核扫描所读的元数据。保存和重开均顺序读取整个镜像计算 SHA-256，包括当前分区以外的内容，耗时随镜像大小增加。跨进程重开不一定更快。复制到另一文件、内容变更、版本或范围不匹配时请重新扫描。无排他锁，使用期间请保持镜像不变。
- 保存文件包含版本信息、来源信息、目录记录和校验和。只接受受限的数据记录，在内存中重建 SQLite 表。校验和用于发现错误，无法证明作者身份。请只加载可信来源的索引。文件名仅作数据展示，预览和占用检查始终回到镜像重新解析，不因索引命中而放宽删除候选限制。
- 已保存索引限制为 112 MiB，单行最多 26 KiB，目录记录和路径仍遵守下文的原有限额。命令行和 GUI 保存时不会覆盖同名文件。取消会清理临时文件，进程被强制终止可能留下同目录的 `.odix-*` 临时文件。

## 目录树与组合搜索

在「浏览文件」建立或载入索引后，点击「目录树与筛选」。展开根目录后单击文件夹，默认只看直接子项。勾选「包含下级目录中的记录」可查整棵子树。目录按需从 SQLite 加载，每批 100 个，双击「加载更多」继续。点击「全部记录」清除目录范围，点击「重置组合条件」恢复默认排序和组合条件。弹窗的条件与主窗口路径、最小大小、仅删除记录一起生效。取消查询会保留上一次完整结果。

| 用途 | CLI 的 files 参数 | MCP 的 list_files 参数 | 语义 |
| --- | --- | --- | --- |
| 指定目录 | `--parent`、`--recursive` | `parent`、`recursive` | 使用索引中区分大小写的原始绝对路径，根为 /。递归只含后代。省略父目录查全部 |
| 分组和类型 | `--group`、`--kind` | `group`、`kind` | all / linked / unlinked 和 all / file / directory。先查 parent=/、group=linked、kind=directory 获取可展开目录 |
| 查找及排除 | `--contains`、`--name`、`--exclude`、`--extension` | `contains`、`name`、`exclude`、`extension` | 分别为路径包含、名称包含、名称排除、末级扩展名相等（可带点）。大小写折叠后按 Unicode NFC 比较，% 和 _ 是普通字符 |
| 状态与大小 | `--deleted`、`--min-size`、`--max-size` | `deleted_only`、`min_size`、`max_size` | 只列删除项可选，大小按字节且包含两端 |
| 修改日期 | `--modified-from`、`--modified-to` | `modified_from`、`modified_to` | YYYY-MM-DD，含起止日，可单侧限定，排除时间未知项 |
| 时间状态 | `--time-state` | `time_state` | all 全部，known 已知，unknown 时间未知，zoned 时间与偏移已知，unzoned 时间已知但偏移未知。unknown 与日期范围互斥 |
| 排序 | `--sort`、`--descending` | `sort`、`descending` | scan、path、name、extension、size、modified、entry_offset，默认扫描顺序。主键相同始终保留原扫描顺序，修改时间未知始终排在最后 |
| 结果详情 | `--details` | `details` | 旧式查询默认沿用原字段。启用详情或非默认组合条件时增加 parent、name、unlinked、modified、utc_offset_minutes、modified_source |

所有条件同时满足才返回。用同一个索引、相同条件和排序逐页读取，修改条件后从第一页开始。子目录查询使用内存 SQLite 的父目录索引。子串匹配和排序可能扫描内存表，使用期间不会重新遍历镜像目录。以下两个命令复用同一份索引。

```powershell
python -m opendisk files .\disk.img --part 1 --load-index .\disk-p1.odix --parent / --kind directory --group linked --sort name
python -m opendisk files .\disk.img --part 1 --load-index .\disk-p1.odix --parent /文档 --recursive --name 报告 --exclude 草稿 --extension pdf --min-size 128 --max-size 1048576 --modified-from 2024-01-01 --modified-to 2024-12-31 --sort modified --descending
```

时间按记录原有日历筛选、排序，未按全球时间线换算。NTFS 优先采用 $STANDARD_INFORMATION 的修改时间，缺失或异常时尝试所选 $FILE_NAME 副本（可能滞后），UTC 偏移为 0。exFAT 仅在有效位存在时保留有符号偏移，FAT16/32 时区未知。FAT 和 exFAT 复用 Dissect 的 DOS 时间转换并拒绝零月、零日等无效值。NTFS 保留 100 ns 刻度，FAT 分辨率为 2 秒，exFAT 可到 10 ms。详情中的时间及分钟偏移分开给出，未知字段为 null，不使用本机时区补全。时间仅为目录元数据。

新扫描保存为 OpenDisk-directory-2。0.9.4 和 0.9.5 的旧索引可直接查询，不读取目录补时间，时间全部未知。旧索引另存仍使用旧格式。需要时间字段时请显式重新扫描并保存到新文件。旧版程序不能读取新格式。NTFS 缺失父引用的记录单独分组。旧索引只能按 /[未关联]/ 前缀推断，可能与真实同名目录混淆。目录范围按路径和分组确定，同组同路径的目录共享范围。重名记录看 entry_offset，NTFS 备用流再看 stream_id。备用流通过原「列出备用流」单独查询，不作为独立文件参与搜索。

## 文件分布、碎片与数据扇区

在「浏览文件」选中普通文件。NTFS 可先列出并选择备用流。点击「文件分布」查看当前流的连续段数、分配证据、文件范围和镜像位置。上方位置图按所选卷的范围缩放，只绘制本页可定位的数据段，蓝色为当前选择。小段会放宽以便点击，精确数值以表格为准。

选择任一行可跳到段首。也可输入文件内的字节位置，按「定位字节」再点「跳到数据扇区」。程序会复核映射，打开扇区并高亮对应字节。原来的双击文件或「定位原始记录」仍然跳到目录项或 MFT 记录。关闭文件分布窗口可取消后台检查。

### CLI 和 MCP

示例中的分区号、记录偏移、备用流 ID、索引路径和扇区号均须按实际镜像替换。纯卷省略 `--part`。

```powershell
python -m opendisk extents .\disk.img 1049600 --part 1 --limit 25
python -m opendisk extents .\disk.img 1049600 --part 1 --stream-id 192 --file-offset 513 --load-index .\disk-p1.odix
python -m opendisk image .\disk.img --lba 2052
```

MCP 先用 `list_files` 获取 `entry_offset`，可选用 `list_streams` 获取 `stream_id`。调用 `file_extents` 时复用同一 `source_id` 和分区，若已打开扫描，可同时传 `scan_id` 以核对来源和记录。按 `file_offset` 定位时从目标所在段列起。`location` 给出指定字节的地址，`extents` 中的地址是各段起点。后续分页省略 `file_offset` 并将 `next_skip` 作为 `skip`。当 `can_jump` 为真时，可用 `read_sector` 读取同一镜像的 `lba`，在返回内容中按 `within_sector` 定位。CLI 使用相同的扇区大小和 `image --lba`。

| 字段 | 含义 |
| --- | --- |
| entry_offset | 记录在镜像中的字节位置，独立于流的内容起点 |
| file_offset、length | 在选中流内从 0 开始的字节位置及长度。结束位置不含在段内 |
| image_offset、lba、within_sector | 从整份 RAW 镜像起点计算的字节位置、逻辑扇区号和扇区内字节位置，包含分区起点。无目标时均为 null |
| layout、physical_runs | 按文件顺序合并物理相邻的簇，计算覆盖文件长度所需的外部连续段数。连续为 contiguous，碎片为 fragmented，驻留为 resident，空文件为 empty，信息不足为 unknown。驻留没有独立外部簇 |
| kind | data 为外部数据，resident 为记录内字节，fixup 为 NTFS 更新序列中保存的原始字节，logical_zero 为未初始化的逻辑零，unknown 为缺少可靠映射 |
| allocation | 顶层为完整分配检查及原因，各段分别给出 allocated、free、mixed、unknown、resident 或 not_applicable。按位图检查时可能能确认现存文件的几何位置但无法确定占用状态 |
| matched、next_skip、partial | 分别为拆分后的总行数、下一页起点和映射是否有未知区间。逻辑零和更新序列会增加行数，行数不能直接当成碎片数 |
| jumpable_bytes、logical_zero_bytes | 当前流可定位到镜像的字节总数，以及按逻辑零读取的字节总数。两者均跨全部页统计 |

### 证据与限制

- 复用 Dissect 的 NTFS 属性和数据段、exFAT 结构以及 TSK 对现存 FAT16/32 文件的簇链解析。OpenDisk 核对边界、重叠、链尾、位图和目录范围。exFAT 沿用现有受限簇链遍历，保留删除记录和循环检查。NTFS 驻留内容按 MFT 自身的分段和更新序列回溯。
- 现存文件的分配位图缺失时可能显示已验证的数据位置，占用标为未知。发现分配冲突会禁止整流跳转。已删除的 NTFS 非驻留数据和 exFAT 文件须先核对全部所需簇。已删除 FAT 文件仅可定位空闲首簇，绝不推测后续簇。空闲不能证明内容完整。逻辑零没有可跳转地址。无效、越界或不支持的映射会拒绝操作或明确显示未知。
- 仅支持普通 RAW 镜像。每次最多检查 1,048,576 个外部簇、65,536 个数据段及 32 MiB 分配位图。NTFS 仍限基础记录，暂不支持压缩、加密、稀疏和依赖扩展记录的映射。数据段定位只返回元数据，原有内容预览仍限制为每页 4096 B、起点不超过 64 MiB。
- 支持旧版和新版 `.odix`。索引不缓存数据段。重开索引仍校验整个镜像指纹，同一会话复核镜像标识、大小、修改时间、扇区和卷范围，并重新解析所选记录。保持源不变。每次查询或跳转可能需要重新检查 MFT、目录或分配位图。

## 删除文件占用检查

在「浏览文件」选中已删除的普通文件，点击「检查占用」。MCP 使用 check_allocation，命令行示例为 `python -m opendisk allocation disk.img 1049600 --part 1`，偏移请替换为 files 返回的 entry_offset。

| status | 解释 |
| --- | --- |
| free | 文件范围内所检查的数据簇均标为空闲，无法据此判断内容是否完整 |
| conflict | 至少一个被检查的簇没有标为空闲 |
| partial | FAT 多簇文件只有首簇可核对 |
| resident | NTFS 数据驻留在文件记录内 |
| empty | 记录标示文件大小为零 |
| unknown | 缺少可信映射、位图异常、记录不适用或超出检查限制 |

NTFS 使用卷分配位图和普通非驻留数据段。exFAT 检查活动分配位图，支持单簇或连续文件。FAT16 和 FAT32 只检查首簇。位图最多 32 MiB，单次位图核对最多 1048576 簇。结果仅描述镜像采集时的分配状态，不推算恢复概率。预览会重新核对，不沿用先前的检查结果。

## JPEG / PNG 图片检查与缩略图

在「浏览文件」中选中普通文件，或先列出并选择 NTFS 备用流，点击「图片检查」。每次只检查当前流，从流首识别签名。扩展名仅用于给出不匹配提示。点击「取消检查」可停止，关闭弹窗也会请求取消。缩略图按原始像素方向显示，不应用 EXIF 旋转。原有「预览内容」仍按文件偏移每页最多 4096 B。

```powershell
python -m opendisk check-image .\volume.img 12800
python -m opendisk check-image .\disk.img 1049600 --part 1 --load-index .\disk-p1.odix --thumbnail
python -m opendisk check-image .\disk.img 1049600 --part 1 --stream-id 192
```

示例偏移和流 ID 需换成同一镜像、分区的 `files` 和 `streams` 实际结果。MCP 用 `check_image`，传入 `source_id` 和 `entry_offset`，可选 `part`、`stream_id`、`scan_id`、`thumbnail`。CLI 和 MCP 默认只给证据。显式请求缩略图才返回 `thumbnail.base64`，内容为重新编码的 PNG，不携带原始元数据，不返回原文件。按需检查，不会批量打开匹配项。

| 字段或状态 | 含义 |
| --- | --- |
| `format` | 内容签名为 JPEG、PNG 或未知。另列 `extension_matches`，缺少扩展名或未识别时为空 |
| `status=decoded` | 已读取完整逻辑输入，通过本版结构检查，并用 Pillow 在预算内加载全部像素。仅此状态可生成缩略图 |
| `status=decode_failed` | 所选流的完整输入已取得，结构校验或解码失败。文件本身被截断时仍可能识别出格式和尺寸 |
| `status=not_checked` | 查看 `reason` 和 `message`。未检查不代表文件损坏 |
| `incomplete`、`unsupported` | 空流、首簇以外无可信映射、未初始化尾部，或缺少支持的签名、多帧及其他不支持的内容 |
| `allocation_blocked`、`invalid_mapping` | 簇分配冲突、删除项的分配状态不可核实或映射异常。无可用数据时不读取内容 |
| `input_budget`、`pixel_budget`、`metadata_budget` | 输入、像素或边长、PNG 元数据超过预算 |
| `cancelled`、`timeout`、`busy` | 主动取消、超过解码时限、已有检查进行中。客户端撤销 MCP 请求时可能直接结束调用 |
| `memory_budget`、`output_budget`、`worker_error` | 内存不足、输出超限、工作进程不可用或异常退出 |

查看 `bytes_read`、`size`、`valid_bytes` 和 `allocation` 判断覆盖范围。沿用文件分布的映射验证、删除项分配核对、索引来源和记录核对。旧索引不缓存内容。无效授权、来源变化、用户指定的记录或流不存在时直接报错。FAT 删除项只认可已核实空闲的首簇，超出时至多读取 8 B 签名，不补零猜测后续内容。现存文件可在位图缺失但映射有效时检查，分配状态保留未知。**识别、缩略图和解码通过都不能证明文件与原件一致，也不能证明已成功恢复。** 编码器可容忍部分损坏和尾随数据。本版不检查全部 JPEG 标记、附加内容或原始校验值。

| 限制项 | 上限 |
| --- | --- |
| 单次输入 | 4 MiB。超限只探测最多 8 B 签名。元数据读取沿用原文件分布上限 |
| 单幅图像 | 16,000,000 像素，任一边最多 16,384 px |
| PNG 附加文本 | 单块解压 256 KiB，累计文本预算 1 MiB |
| 缩略图 | 保持比例，不放大，最长边 256 px，PNG 编码最多 320 KiB（Base64 前） |
| 并发与时间 | 每个应用实例同时检查 1 项。工作进程启动与解码共 8 秒，前置文件映射和索引指纹检查另计 |

使用 Pillow 13.0.0，许可 MIT-CMU，随包附带许可及第三方声明。仅在内部工作进程对内存字节启用 JPEG、PNG 读取，禁用截断容忍和无限像素解压。对 PNG 额外校验块和 IEND，重新打开后调用 `load()` 完整解码，完成后才缩小。通过定长共享内存传递数据，不传入镜像路径，不启动外部查看器，不将原图或缩略图另存。进程隔离便于超时终止，不提供操作系统级安全沙箱。

## 只读预览

在「浏览文件」标签页中选中普通文件，点击「预览内容」。可打印 UTF-8 显示为文本，其他数据以十六进制显示。每页最多预览 4096 字节，不调用外部程序打开文件。双击列表项仍定位到元数据。

命令行示例使用 files 返回的 entry_offset，替换为实际十进制字节偏移，沿用同一个分区序号和扇区大小。

```powershell
python -m opendisk preview .\disk.img 1049600 --part 1 --length 512
```

- NTFS 支持驻留数据和普通非驻留数据，含可完整核对的已删除碎片文件。暂不预览压缩、加密或稀疏数据流。
- FAT16 / FAT32 按簇链读取。删除记录仅在首簇的 FAT 项为空闲时预览该簇，数据仍有可能已被覆盖。
- exFAT 支持现存文件的连续簇和 FAT 链。已删除文件限单簇或连续簇。
- 对已删除的 NTFS 非驻留文件和 exFAT 非空文件，三个入口均在同一个只读句柄内核对整个文件所需簇。即使只请求 1 字节，只要有簇被占用、位图异常或无法完整核对，就拒绝预览。全部空闲时标为候选数据，内容可能已被覆盖或清零。未初始化的逻辑字节显示为零。
- 预览不会导出文件，也不提供恢复成功率。只有执行独立 PhotoRec 导出流程才会启动外部恢复程序。

## NTFS 备用数据流（ADS）

同一个 NTFS 文件还可以带有命名数据流。例如浏览器可能把下载来源保存在 `Zone.Identifier` 中。文件列表中的大小仍对应默认数据流。

1. 在「浏览文件」选中 NTFS 普通文件，点击「列出备用流」。每次加载 10 条，有后续结果时点「加载更多」。
2. 在下拉框切换数据流，查看名称、大小、驻留状态和记录内 ID。点击「预览内容」，或对删除记录点击「检查占用」。切换文件会回到默认数据流，切换流会将偏移清零。
3. MCP 先用 `list_files` 得到 `entry_offset`，再以同一 `source_id`、分区和记录调用 `list_streams`。将 `streams` 中的整数 `stream_id` 传给 `preview_file` 或 `check_allocation`。省略此参数仍操作默认流。流名仅用于显示，不会作为本机文件路径打开。

命令行示例中的偏移和 ID 需换成实际返回值。纯卷镜像省略 `--part`。

```powershell
python -m opendisk streams .\disk.img 1049600 --part 1 --skip 0 --limit 25
python -m opendisk preview .\disk.img 1049600 --part 1 --stream-id 192 --file-offset 0 --length 512
python -m opendisk allocation .\disk.img 1049600 --part 1 --stream-id 192
```

- 复用 Dissect 的属性头、名称、驻留内容和数据段读取能力。OpenDisk 核对属性内名称与内容的边界，保留基础记录中的 ID，并验证同一记录中选择的流。ID 只在该镜像和记录内有意义。
- 只列基础记录中的命名 `$DATA` 起始属性，不跟随属性列表到扩展记录。存在属性列表、续段或跳过异常项时 `partial` 为真。`invalid` 统计跳过的异常项，包含名称无法解码或含不可打印字符的流。存在 `reason` 的条目仅展示元数据，例如压缩、稀疏、加密或映射不完整的流。
- 已删除的非驻留备用流会按其自身大小和簇链重新核对整条流的分配状态。即使默认流可读，备用流也可能被拒绝。空闲不保证内容完整。

## 文件内容分页

GUI 文件列表的「文件偏移 (B)」可在文件内定位，CLI `preview --file-offset 512` 和 MCP `preview_file.file_offset` 共用此实现。仅支持普通镜像，每页最多 4096 字节，偏移上限 64 MiB。`file_offset` 是文件内偏移，而 `entry_offset` 是镜像中的目录记录偏移；`next_offset` 为下一可读取位置，`null` 代表没有可继续的页。已删除的 FAT 文件仅支持首簇，NTFS 非驻留和 exFAT 仍先校验全部文件簇，空闲状态不等于原文件可恢复。未初始化区域显示逻辑零，不读取对应磁盘旧字节。

## GPT 独立校验状态

镜像参数、CLI `image` 及 MCP `inspect_image` 提供主表和备份表分别校验的状态 `gpt_health`：签名、表头 CRC、分区项 CRC、布局有效性和错误原因。`null` 表示未检查，而非通过。仅双表都有效时比较一致性，冲突时不采用布局。布局来源可为主表、备份表或双表。分区表通过不代表文件系统或文件内容正常。物理设备不进行此检查。

## 使用范围

- 设备列表优先查询 Windows Storage 模块。查询失败时尝试 Win32 几何信息和可访问的本地盘符，无法确认对应关系时分别显示。物理设备只查元数据。其他系统目前以镜像为主，未实机验证。
- 打开未压缩的原始镜像后，双击分区跳到起始扇区。彩色条按偏移和容量比例绘制，灰色区域只表示没有显示分区信息。十六进制视图一次读取一个逻辑扇区。
- 自动模式按 512、4096 字节的顺序检查 GPT 签名，未命中默认 512。4Kn MBR 镜像请在打开前选择 4096 B。支持 MBR 主分区和 EBR 链，最多检查 1024 个 EBR。GPT 主表和末扇区备份表独立校验表头、范围和数组 CRC。只有一份有效时显示来源警告，两份有效但内容冲突时不展示布局。数组最多 16384 项、16 MiB。损坏时保留十六进制浏览。解析结果不能直接用于还原。
- 浏览、搜索和 FAT 扫描前后核对文件标识、大小和修改时间。没有快照或排他锁，仍请保持源文件不变。不要把 VHDX、压缩镜像或设备路径当成 RAW 镜像。

## 搜索与文件目录

- 搜索支持 1–4096 字节的十六进制模式。命令行使用字节偏移，GUI 从当前扇区开始，重复搜索同一模式可定位下一处。搜索和目录扫描支持取消。
- 对完整磁盘镜像，先用 image 查看分区，然后给 files 传入按起始地址排序的序号，从 1 开始，与分区名称中的数字可能不同。纯卷镜像省略 --part。界面中单击分区后切换到「浏览文件」，可按路径片段过滤已加载记录或勾选「仅删除记录」。回车或点击「查询全部」按当前条件查询索引。双击记录可定位到镜像中的元数据起点，不代表文件内容的起点。
- NTFS 3.x 读取 MFT 基础记录，支持非连续数据段、更新序列核对、父目录序号校验。普通记录每条显示一个名称，不展开全部硬链接和属性列表扩展记录。备用数据流可在选中文件后单独列出。父目录缺失、序号不符或引用循环时标为 [未关联]。不扫描系统保留记录。entry_offset 为 MFT 记录起点，first_cluster 为空。单次最多读取首个未命名 MFT 数据属性所覆盖的前 128 MiB、10 万条记录，任一达到即停止。partial 表示 MFT 扫描范围受限。
- exFAT 校验主引导区和文件目录项集，支持连续目录、FAT 链及跨簇名称。删除项仅在恢复使用位后校验和匹配时列出，不遍历已删除目录。列目录时不检查分配位图或备份引导区。NTFS 和 exFAT 的 invalid 统计检测到并跳过的异常记录，无法代表全部丢失文件数量。
- FAT16 和 FAT32 的目录项存入内存 SQLite，默认在会话结束时释放。扫描只遍历现存目录链，遇目录结束标志停止。支持校验现存长文件名，短名称按 CP437 解码，其他代码页可能乱码。删除记录仅展示短名称残片，? 代表未知首字节。entry_offset 是目录项在镜像中的字节位置。目录查询本身不读取文件内容。预览与所选文件另存各自执行额外核对。
- FAT 和 exFAT 每次扫描最多读取 32 MiB 目录数据。各格式共用内存 SQLite 索引，最多 10 万条记录、16 MiB 路径文本。默认显示前 500 条，可用 --limit 调整到最多 10000 条。truncated 表示匹配条目超过显示上限。删除标记只说明目录项或 MFT 记录状态，未检查原数据是否被覆盖。
- GUI 中扇区浏览、搜索、目录扫描、SMART 和 TestDisk 按已知物理盘或镜像路径排队。设备枚举、初次打开和独立 PhotoRec 进程不在此互斥范围内。跨进程、未知卷映射或不同路径指向同一文件时不能保证互斥。

## 内置 SMART 组件

Windows x64 版将官方 smartmontools 7.5 r5714 的 `smartctl.exe` 和 `drivedb.h` 嵌入单文件程序。GUI 和源码 CLI 使用项目内固定路径，运行前核对两份文件的 SHA-256。组件缺失或校验失败时停止该操作，不从当前目录或 PATH 加载同名程序。按需启动独立进程，不安装 smartd 服务，不自动更新数据库或申请管理员权限。

- 选择「帮助 → 检查内置 smartctl」或运行 `python -m opendisk smart --version`，执行离线版本检查。只调用 `-j -V`，不打开设备。
- 「磁盘健康」保留原有操作。仅在用户选定物理盘并主动查询时使用固定的 `-a -j` 参数，结果保留原始 JSON 和退出码。非零退出码可包含健康告警。当前版本未在实体盘上验证。没有启用 SMART、自检任务、设置修改或写入入口。
- MCP 的 `smartctl_info` 仅在进程内校验组件并返回元数据。结果中的 `executed=false` 表示未启动 smartctl。MCP 不接受设备号或可执行参数，避免将物理设备访问授予 AI 客户端。

## 来源和许可

Copyright © 2026 Wenbo-Zhong 和 OpenDisk 贡献者。

除另有标注的第三方材料外，你可以按自由软件基金会发布的 [GNU 通用公共许可证第 3 版](LICENSE)（`GPL-3.0-only`）使用、修改和再分发 OpenDisk。程序按现状提供，在适用法律允许的范围内不提供任何担保，包括适销性和特定用途适用性担保。

源码及构建脚本见 [OpenDisk 仓库](https://github.com/Wenbo-Zhong/OpenDisk)。第三方组件保留上游版权和许可。

[smartmontools](https://www.smartmontools.org/) 使用 GPL-2.0-or-later。便携 ZIP 的 `licenses/smartmontools/` 包含许可、作者、来源、哈希和构建说明，`sources/smartmontools-7.5.tar.gz` 包含该版完整上游源码。构建使用 `opendisk/vendor/smartmontools/` 内已校验文件，无需联网或运行安装程序。更新步骤见该目录 NOTICE.md。

dissect.ntfs、dissect.fat 使用 AGPL-3.0-or-later。与 AGPLv3 组件组合时，请留意 [GPLv3 第 13 条](https://www.gnu.org/licenses/gpl-3.0.html#section13)和 [AGPLv3 第 13 条](https://www.gnu.org/licenses/agpl-3.0.html#section13)对网络交互的要求。pytsk3、dissect.util、dissect.cstruct 使用 Apache-2.0，pytsk3 还附带底层组件的独立许可。向他人分发打包程序前，请核对实际包含的组件、许可声明和对应源码的交付方式。

## 工具命令

仅 TestDisk 和 PhotoRec 需要将可信安装目录加入 PATH。工具按需调用，缺失时其他功能仍可使用。

| 命令示例 | 行为 |
| --- | --- |
| `python -m opendisk smart 0` | smartctl -a -j 查询 Windows 物理盘 0，保留原始报告和退出码。部分设备需要额外权限。 |
| `python -m opendisk testdisk .\disk.img` | testdisk_win 或 testdisk 以 /list 模式列出镜像信息，不执行恢复。 |
| `python -m opendisk photorec .\disk.img E:\Recovered` | 在已有目录下创建唯一子目录并启动 photorec_win 或 photorec，由用户在独立终端选择扫描选项。 |

PhotoRec 会写入导出文件和工作记录。请使用另一块空间充足的健康磁盘，避免覆盖待恢复数据。界面关闭不会停止独立 PhotoRec 进程。Windows 之外的交互终端支持尚未验证。

## 代码结构

- `opendisk/image.py` 定义统一数据模型、只读镜像解析和扇区分页。
- `opendisk/deep.py` 共用批量扫描、检查点复核及候选边界，`carve_bounds.py` 负责连续输入定界，`deep_dialog.py` 提供扫描与续扫界面。使用 `dist\OpenDisk.exe --smoke-test-deep <合成镜像>` 验证 `tests/test_deep.py` 中的 gallery 夹具，关闭设备枚举。
- fat.py、exfat.py、ntfs.py 负责各格式的元数据读取，catalog.py 统一内存索引和筛选，index_file.py 负责索引持久化与来源核验，jobs.py 负责按资源排队。
- `opendisk/backend.py` 和 `opendisk/windows.py` 负责设备查询、SMART 和恢复工具适配。
- `opendisk/gui.py` 和 `opendisk/__main__.py` 分别负责图形界面和命令行。
- `opendisk/wizard.py` 统一向导的场景范围、分页、选择复核和清单，`opendisk/wizard_dialog.py` 负责图形步骤与专业模式交接。
- `opendisk/extents.py` 统一数据段、分配证据与字节定位，`opendisk/extent_dialog.py` 显示卷内位置图、分页和跳转操作。
- `opendisk/picture.py` 读取已验证的数据段并管理解码任务，`picture_codec.py` 仅处理内存数据，`picture_dialog.py` 显示结果和取消进度。
- `opendisk/export.py` 负责共享预检与受控执行，`export_dialog.py` 提供清单确认，`export_target.py` 隔离 Windows 文件句柄操作。
- `opendisk/discovery.py` 共用限定范围查找、结构探测和重叠检查，`opendisk/discovery_dialog.py` 提供查找窗口。
- `tests/` 使用临时文件和模拟外部进程。窗口测试需要已安装的 wxPython 和图形会话。

`dist\OpenDisk.exe --smoke-test-wizard <deleted|damaged|lost> <合成镜像>` 离屏验证实际向导和专业模式交接，关闭设备枚举。三个夹具依次来自 `tests/test_ntfs.py` 的 sample()、sample(True) 和 `tests/test_discovery.py` 的 lost()。

`dist\OpenDisk.exe --smoke-test-smartctl` 离屏检查内置组件，仅调用版本接口。测试使用临时普通文件与模拟设备元数据。窗口冒烟测试跳过设备枚举。`dist\OpenDisk.exe --smoke-test` 检查窗口基本控件。可在参数后附加临时 NTFS 纯卷镜像路径，进一步测试首行普通文件的第一个可读备用流。开发验证可用 `dist\OpenDisk.exe --smoke-test-index <合成镜像>` 离屏验证保存、释放、重开、筛选和备用流预览，仅适用项目专用 sample.bin 合成夹具。`--smoke-test-extents` 进一步测试第二条备用流的碎片位置、跳转和高亮，仅使用 `tests/test_ads.py` 的 free 合成镜像。`--smoke-test-picture` 使用 `tests/test_picture_interfaces.py` 生成的专用 exFAT 图集，离屏检查五种情况。`--smoke-test-discovery` 使用 `tests/test_discovery.py` 生成的双卷合成镜像，离屏验证查找、打开、筛选、预览与释放。`--smoke-test-export` 仅用于 `tests/test_ntfs.py` 的 sample 合成镜像，在独立临时目录模拟确认、迟到冲突和部分成功。需要测试块设备写入时，先迁移到虚拟机，使用专用可丢弃虚拟盘，确认不直通宿主物理盘。实体盘写入测试另行安排。
