import json
from concurrent.futures import CancelledError
from threading import Event
import wx

from . import backend, image, catalog, index_file, search, compare
from .search_dialog import SearchDialog
from .jobs import Scheduler, resources
from .preview import preview
from .allocation import assess


from .layout import DeviceTree, Map, size, icon, device_name
from . import partition_map


class RecordsPanel(wx.Panel):
    """Filter displayed rows locally and navigate to a metadata record."""

    def __init__(self, parent, result, part=None):
        super().__init__(parent)
        self.frame = wx.GetTopLevelParent(parent)
        self.disk = self.frame.candidate or self.frame.disk
        self.part = part
        self.pending = None
        self.ntfs = result["filesystem"] == "NTFS"
        self.rows = result["files"]
        self.visible = []
        root = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(root)
        label = result["note"]
        if self.frame.candidate:
            label = (
                f"未确认候选卷 · 只读    起点 {self.disk.volume_start:,} B    长度 {self.disk.volume_size:,} B    释放索引可退出。\n"
                + label
            )
        note = wx.StaticText(self, label=label)
        note.Wrap(635)
        root.Add(note, 0, wx.ALL, 5)
        self.checked = self.frame.export_entries
        self.export_dialog = None
        self.listing = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.listing.EnableCheckBoxes()
        self.listing.Bind(wx.EVT_LIST_ITEM_CHECKED, self.mark_file)
        self.listing.Bind(wx.EVT_LIST_ITEM_UNCHECKED, self.mark_file)
        self.restoring = False
        for i, (label, width) in enumerate(
            [
                ("路径", 278),
                ("状态", 72),
                ("类型", 72),
                ("大小 (B)", 120),
                ("记录偏移 (B)", 130),
                ("修改时间", 264),
                ("时间来源", 165),
                ("分组", 76),
            ]
        ):
            self.listing.InsertColumn(i, label, width=width)
        root.Add(self.listing, 1, wx.EXPAND | wx.ALL, 5)
        if self.ntfs:
            bar = wx.BoxSizer(wx.HORIZONTAL)
            self.fetch_streams = wx.Button(self, label="列出备用流")
            self.fetch_streams.SetToolTip(
                "读取所选文件基础记录中的 NTFS 命名数据流（ADS）"
            )
            self.fetch_streams.Bind(wx.EVT_BUTTON, self.load_streams)
            self.streams = wx.Choice(self, size=(190, -1))
            self.streams.SetMinSize((190, -1))
            self.streams.Bind(wx.EVT_CHOICE, self.change_stream)
            self.stream_status = wx.StaticText(
                self, size=(145, -1), style=wx.ST_ELLIPSIZE_END
            )
            bar.Add(self.fetch_streams, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
            bar.Add(self.streams, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
            bar.Add(self.stream_status, 0, wx.ALIGN_CENTER_VERTICAL)
            root.Add(bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.content = wx.TextCtrl(
            self, size=(-1, 100), style=wx.TE_MULTILINE | wx.TE_READONLY | wx.HSCROLL
        )
        self.content.SetFont(wx.Font(wx.FontInfo(10).Family(wx.FONTFAMILY_TELETYPE)))
        root.Add(self.content, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        bottom = wx.BoxSizer(wx.HORIZONTAL)
        self.status = wx.StaticText(self)
        selection = wx.BoxSizer(wx.HORIZONTAL)
        selection.Add(self.status, 1, wx.ALIGN_CENTER_VERTICAL)
        self.export_btn = wx.Button(self, label="另存勾选文件…")
        self.export_btn.SetToolTip(
            "勾选最多 100 个普通文件，跨页保留。只导出默认流，确认前不写入。"
        )
        self.export_btn.Bind(wx.EVT_BUTTON, self.show_export)
        self.clear_btn = wx.Button(self, label="清空勾选", style=wx.BU_EXACTFIT)
        self.clear_btn.Bind(wx.EVT_BUTTON, self.clear_checked)
        selection.Add(self.export_btn, 0, wx.RIGHT, 6)
        selection.Add(self.clear_btn)
        root.Add(selection, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        bottom.AddStretchSpacer()
        self.go = wx.Button(self, label="定位原始记录")
        self.extent_btn = wx.Button(self, label="文件分布…", style=wx.BU_EXACTFIT)
        self.extent_btn.SetToolTip(
            "查看当前数据流的连续段、碎片和分配证据，按文件内偏移定位扇区"
        )
        self.extent_btn.Bind(wx.EVT_BUTTON, self.show_extents)
        self.extent_dialog = None
        self.picture_dialog = None
        self.picture_btn = wx.Button(self, label="图片检查…", style=wx.BU_EXACTFIT)
        self.picture_btn.SetToolTip(
            "按内容识别 JPEG / PNG，检查完整像素解码并显示受限缩略图"
        )
        self.picture_btn.Bind(wx.EVT_BUTTON, self.show_picture)
        self.peek = wx.Button(self, label="预览内容")
        self.file_offset = wx.TextCtrl(self, value="0", size=(90, -1))
        self.file_offset.SetToolTip(
            "文件内字节偏移。内容预览限制为 0–64 MiB，文件分布可定位流内任意字节。"
        )
        bottom.Add(
            wx.StaticText(self, label="文件偏移 (B)"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            3,
        )
        bottom.Add(self.file_offset, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.peek.SetToolTip(
            "最多显示 4096 字节。已删除的 NTFS 非驻留和 exFAT 文件会先核对全部文件簇是否空闲。"
        )
        self.check = wx.Button(self, label="检查占用")
        self.check.Bind(wx.EVT_BUTTON, lambda e: self.load_preview(allocation=True))
        bottom.Add(self.check, 0, wx.RIGHT, 8)
        bottom.Add(self.peek, 0, wx.RIGHT, 8)
        bottom.Add(self.picture_btn, 0, wx.RIGHT, 8)
        bottom.Add(self.extent_btn, 0, wx.RIGHT, 8)
        bottom.Add(self.go, 0, wx.RIGHT, 8)

        root.Add(bottom, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.total = result["matched"]
        self.listing.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.choose)
        self.listing.Bind(wx.EVT_LIST_ITEM_SELECTED, self.selection)
        self.listing.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.selection)
        self.peek.Bind(wx.EVT_BUTTON, self.load_preview)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.on_destroy)
        self.go.Bind(wx.EVT_BUTTON, self.choose)
        self.populate()

    def mark_file(self, event):
        i = event.GetIndex()
        if self.restoring or not 0 <= i < len(self.visible):
            return
        row = self.visible[i]
        offset = row["entry_offset"]
        if self.listing.IsItemChecked(i):
            if row["directory"] or (
                len(self.checked) >= 100 and offset not in self.checked
            ):
                self.listing.CheckItem(i, False)
                self.status.SetLabel("仅能勾选普通文件，每批最多 100 项。")
                return
            self.checked[offset] = row["path"]
        else:
            self.checked.pop(offset, None)
        self.update_checked()

    def update_checked(self):
        self.export_btn.SetLabel(f"另存勾选文件 ({len(self.checked)})…")
        self.export_btn.Enable(bool(self.checked))
        self.clear_btn.Enable(bool(self.checked))

    def clear_checked(self, event=None):
        self.checked.clear()
        for i in range(len(self.visible)):
            if self.listing.IsItemChecked(i):
                self.listing.CheckItem(i, False)
        self.update_checked()

    def show_export(self, event=None):
        from .export_dialog import ExportDialog

        if not self.checked:
            return
        self.frame.cancel_search()
        with ExportDialog(self) as dialog:
            self.export_dialog = dialog
            try:
                dialog.ShowModal()
            finally:
                dialog.cancel()
                self.export_dialog = None

    def populate(self, event=None):
        self.reset_preview()
        query = search.fold(self.frame.query.GetValue())
        value = self.frame.minimum.GetValue().strip()
        minimum = int(value) if value.isdecimal() and len(value) <= 19 else 0
        self.visible = [
            r
            for r in self.rows
            if (not self.frame.deleted.GetValue() or r["deleted"])
            and query in search.fold(r["path"])
            and r["size"] >= minimum
        ]
        self.listing.Freeze()
        self.restoring = True
        try:
            self.listing.DeleteAllItems()
            for i, r in enumerate(self.visible):
                self.listing.InsertItem(i, r["path"])
                self.listing.SetItem(i, 1, "删除" if r["deleted"] else "现存")
                self.listing.SetItem(i, 2, "目录" if r["directory"] else "文件")
                self.listing.SetItem(i, 3, str(r["size"]))
                if r["entry_offset"] in self.checked:
                    self.listing.CheckItem(i, True)
                self.listing.SetItem(i, 4, str(r["entry_offset"]))
                self.listing.SetItem(i, 5, search.time_label(r))
                self.listing.SetItem(i, 6, r.get("modified_source") or "未知")
                self.listing.SetItem(i, 7, "未关联" if r.get("unlinked") else "已关联")
            if self.visible:
                self.listing.Select(0)
        finally:
            self.listing.Thaw()
            self.restoring = False
        self.update_checked()
        self.reset_selection()
        start = self.frame.page_start
        if self.frame.applied_filters != self.frame.filters():
            self.status.SetLabel(
                f"本页筛选 {len(self.visible)} 项    按回车或点击「查询全部」筛选整个索引"
            )
        else:
            span = f"{start + 1}–{start + len(self.rows)}" if self.rows else "0"
            self.status.SetLabel(
                f"匹配 {self.total:,} 项    本页 {span}    共 {self.frame.directory_index.info['records']:,} 项"
            )

    def reset_preview(self):
        if self.pending:
            self.pending.set()
            self.pending = None
        self.content.Clear()

    def on_destroy(self, event):
        if event.GetEventObject() is self and self.pending:
            self.pending.set()
        event.Skip()

    def selection(self, event):
        self.reset_selection()
        event.Skip()

    def reset_selection(self):
        self.reset_preview()
        self.file_offset.ChangeValue("0")
        if self.ntfs:
            self.next_skip = 0
            self.streams.Clear()
            self.streams.Append("默认数据流")
            self.streams.SetSelection(0)
            self.stream_status.SetLabel("")
            self.fetch_streams.SetLabel("列出备用流")
        self.update_actions()

    def selected_stream(self):
        if self.ntfs and self.streams.GetSelection() > 0:
            return self.streams.GetClientData(self.streams.GetSelection())
        return None

    def update_actions(self):
        index = self.listing.GetFirstSelected()
        row = self.visible[index] if 0 <= index < len(self.visible) else None
        self.go.Enable(row is not None)
        ready = bool(row and not row["directory"] and self.pending is None)
        if self.ntfs:
            self.fetch_streams.Enable(ready and self.next_skip is not None)
            self.streams.Enable(ready and self.streams.GetCount() > 1)
            item = self.selected_stream()
            if item and item["reason"]:
                ready = False
        self.peek.Enable(ready)
        self.extent_btn.Enable(ready)
        self.picture_btn.Enable(ready)
        self.check.Enable(ready and bool(row["deleted"]))

    def change_stream(self, event):
        self.reset_preview()
        self.file_offset.ChangeValue("0")
        item = self.selected_stream()
        if item and item["reason"]:
            self.content.SetValue(item["reason"])
        self.update_actions()

    def submit_record(self, work, message, show):
        self.reset_preview()
        stop = self.pending = Event()
        self.update_actions()
        self.content.SetValue(message)

        def finish(task):
            if stop.is_set() or not self or self.pending is not stop:
                return
            self.pending = None
            try:
                result = task.result()
            except Exception as exc:
                self.content.SetValue(str(exc))
            else:
                show(result)
            self.update_actions()

        task = self.frame.pool.submit(
            lambda: work(stop), resources(self.disk, self.frame.disks)
        )
        task.add_done_callback(
            lambda future: None if stop.is_set() else wx.CallAfter(finish, future)
        )

    def load_streams(self, event=None):
        index = self.listing.GetFirstSelected()
        if (
            index < 0
            or not self.ntfs
            or self.next_skip is None
            or self.visible[index]["directory"]
        ):
            return
        offset = self.visible[index]["entry_offset"]
        skip = self.next_skip
        disk, part = self.disk, self.part

        def show(result):
            for item in result["streams"]:
                kind = "驻留" if item["resident"] else "非驻留"
                tag = " · 仅元数据" if item["reason"] else ""
                self.streams.Append(
                    f"#{item['stream_id']}  {item['name']}  ·  {item['size']} B  ·  {kind}{tag}",
                    item,
                )
            self.next_skip = result["next_skip"]
            total = result["matched"]
            self.fetch_streams.SetLabel(
                "加载更多" if self.next_skip is not None else "已加载全部"
            )
            count = self.streams.GetCount() - 1
            self.stream_status.SetLabel(
                f"备用流 {count} / {total}" + ("（部分）" if result["partial"] else "")
            )
            text = "请在上方选择数据流后预览。" if total else "未找到可列出的备用流。"
            if result["partial"]:
                text += f" 结果不完整，跳过 {result['invalid']} 个异常属性，未跟随扩展记录。"
            self.content.SetValue(text + "\n" + result["note"])

        self.submit_record(
            lambda stop: catalog.list_streams(
                disk, offset, part, skip=skip, limit=10, cancel=stop
            ),
            "正在读取 NTFS 备用数据流…",
            show,
        )

    def load_preview(self, event=None, *, allocation=False):
        index = self.listing.GetFirstSelected()
        if index < 0 or self.visible[index]["directory"]:
            return
        offset = self.visible[index]["entry_offset"]
        try:
            file_offset = 0 if allocation else int(self.file_offset.GetValue())
        except ValueError:
            self.reset_preview()
            self.update_actions()
            self.content.SetValue("文件偏移必须为十进制整数")
            return
        item = self.selected_stream()
        stream_id = item["stream_id"] if item else None
        disk, part = self.disk, self.part
        message = (
            "正在核对簇分配状态…"
            if allocation
            else "正在核对删除记录并读取候选内容…"
            if self.visible[index]["deleted"]
            else "正在读取文件内容…"
        )

        def work(stop):
            if allocation:
                return assess(disk, offset, part, stream_id=stream_id, cancel=stop)
            return preview(
                disk,
                offset,
                part,
                length=4096,
                file_offset=file_offset,
                stream_id=stream_id,
                cancel=stop,
            )

        def show(result):
            title = f"备用流 #{stream_id}  {result['stream_name']}\n" if item else ""
            if allocation:
                total = result["total_clusters"]
                counts = f"已查 {result['checked_clusters']} / {total if total is not None else '未知'} 簇    空闲 {result['free_clusters']}    非空闲 {result['allocated_clusters']}"
                self.content.SetValue(
                    title + result["reason"] + "\n" + counts + "\n" + result["note"]
                )
                return
            header = (
                f"{result['note']}   ·   {result['bytes_read']} / {result['size']} B"
                f"   ·   文件偏移 {result['file_offset']} B"
            )
            if result["next_offset"] is not None:
                header += f"   ·   下一页 {result['next_offset']} B"
            if result["deleted"]:
                header = "删除记录   ·   " + header
            text = result["text"]
            if text is None:
                text = "\n".join(
                    f"{result['file_offset'] + i // 3:08X}  {result['hex'][i : i + 47]}"
                    for i in range(0, len(result["hex"]), 48)
                )
            self.content.SetValue(title + header + "\n\n" + text)

        self.submit_record(work, message, show)

    def show_picture(self, event=None):
        from .picture_dialog import PictureDialog

        index = self.listing.GetFirstSelected()
        if index < 0 or not self.picture_btn.IsEnabled():
            return
        stream = self.selected_stream()
        with PictureDialog(
            self,
            self.visible[index]["entry_offset"],
            stream["stream_id"] if stream else None,
        ) as dialog:
            self.picture_dialog = dialog
            try:
                dialog.ShowModal()
            finally:
                dialog.stop.set()
                self.picture_dialog = None

    def show_extents(self, event=None):
        from .extent_dialog import ExtentDialog

        index = self.listing.GetFirstSelected()
        if index < 0 or not self.extent_btn.IsEnabled():
            return
        try:
            start = int(self.file_offset.GetValue())
        except ValueError:
            self.content.SetValue("文件偏移必须为十进制整数")
            return
        item = self.selected_stream()
        stream_id = item["stream_id"] if item else None
        with ExtentDialog(
            self, self.visible[index]["entry_offset"], stream_id, start
        ) as dialog:
            self.extent_dialog = dialog
            try:
                if dialog.ShowModal() == wx.ID_OK and dialog.target:
                    loc = dialog.target
                    self.file_offset.ChangeValue(str(loc["file_offset"]))
                    self.frame.tabs.ChangeSelection(2)
                    self.frame.show_page(loc["lba"], loc["image_offset"])
            finally:
                self.extent_dialog = None

    def choose(self, event):
        index = self.listing.GetFirstSelected()
        if index >= 0:
            self.offset = self.visible[index]["entry_offset"]
            self.frame.tabs.ChangeSelection(2)
            self.frame.show_page(self.offset // self.disk.sector, self.offset)


class Frame(wx.Frame):
    PAGE_SIZE = 500

    def __init__(self, *, load_devices=True):
        super().__init__(None, title="OpenDisk   ·   存储浏览器", size=(1120, 760))
        self.SetMinSize((960, 650))
        self.pool = Scheduler()
        self.search_stop = None
        self.search_future = None
        self.last_hit = None
        self.closed = False
        self.disks = []
        self.notice = ""
        self.disk = None
        self.candidate = self.discovery_dialog = None
        self.repair_dialog = None
        self.undo_receipts = {}
        self.batch_receipts = {}
        self.compare_dialog = None
        self.wizard_dialog = None
        self.deep_dialog = None
        self.ticket = 0
        self.lba = 0

        self.index = self.part_index = -1
        self.gap = None
        self.records = None
        self.directory_index = self.index_path = None
        self.export_entries = {}
        self.syncing = False
        self.CreateStatusBar(2)
        self.SetStatusWidths([-1, 160])
        self.SetStatusText("OpenDisk   |   只读浏览", 1)
        ico = wx.Icon()
        ico.CopyFromBitmap(icon("disk", 32))
        self.SetIcon(ico)
        self.SetTitle("OpenDisk 1.11.0.dev0   ·   磁盘管理与数据恢复")
        panel = wx.Panel(self)
        panel.SetBackgroundColour("#f0f0f0")
        root = wx.BoxSizer(wx.VERTICAL)
        panel.SetSizer(root)
        strip = wx.BoxSizer(wx.HORIZONTAL)
        root.Add(strip, 0, wx.EXPAND | wx.TOP, 2)

        def tool(key, label, fn):
            b = wx.Button(panel, label=label, style=wx.BORDER_NONE | wx.BU_EXACTFIT)
            b.SetBitmap(icon(key, 30), wx.TOP)
            b.SetMinSize((max(64, b.GetBestSize().width + 8), 56))
            b.Bind(wx.EVT_BUTTON, lambda e: fn())
            strip.Add(b, 0, wx.ALIGN_CENTER_VERTICAL)
            return b

        self.open_btn = tool("open", "打开镜像", self.open_image)
        self.wizard_btn = tool("files", "恢复向导", self.recovery_wizard)
        self.wizard_btn.SetToolTip(
            "打开普通镜像后，按误删、丢失分区或目录损坏逐步检查文件"
        )
        self.deep_btn = tool("find", "深度扫描", self.deep_scan)
        self.deep_btn.SetToolTip(
            "在明确范围内按 JPEG、PNG 特征查找连续候选，可使用检查点续扫"
        )
        self.refresh = tool("refresh", "刷新磁盘", self.reload)
        self.browse = tool("files", "浏览文件", self.browse_files)
        self.sectors = tool("sector", "浏览扇区", self.sector_tab)
        self.search_btn = tool("find", "搜索扇区", self.find)
        self.health = tool("health", "磁盘健康", self.smart)
        self.health.SetToolTip(
            "通过内置 smartctl 读取所选磁盘健康报告，不安装服务或自动提权"
        )
        self.lost_btn = tool("find", "查找分区", self.find_volumes)
        self.lost_btn.SetToolTip("在指定字节范围查找丢失分区，只读浏览候选卷")
        self.detect = tool("check", "分区检测", self.testdisk)
        self.detect.SetToolTip("TestDisk 只读列出镜像分区")
        self.photo = tool("export", "PhotoRec", self.export)
        self.photo.SetToolTip("使用 PhotoRec 导出镜像中的文件")
        strip.AddStretchSpacer()
        brand = wx.StaticText(panel, label="OpenDisk")
        brand.SetFont(wx.Font(wx.FontInfo(22).FaceName("Segoe UI").Bold().Italic()))
        brand.SetForegroundColour("#153a62")
        strip.Add(brand, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)
        self.geometry_choice = wx.Choice(panel, choices=["自动扇区", "512 B", "4096 B"])
        self.geometry_choice.SetSelection(0)
        self.geometry_choice.SetToolTip("打开新镜像时使用的逻辑扇区大小")
        strip.Add(self.geometry_choice, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 9)
        root.Add(wx.StaticLine(panel), 0, wx.EXPAND)
        self.graph = Map(panel, self)
        root.Add(self.graph, 0, wx.EXPAND)
        self.title = wx.StaticText(
            panel, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        self.title.SetMinSize((-1, 22))
        title_row = wx.BoxSizer(wx.HORIZONTAL)
        title_row.Add(self.title, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 7)
        self.init_btn = wx.Button(panel, label="初始化镜像为 GPT…")
        self.init_btn.SetToolTip("仅限全零普通镜像。先选择逻辑扇区大小并核对待执行操作。")
        self.init_btn.Bind(wx.EVT_BUTTON, lambda e: self.disk_action("init"))
        title_row.Add(self.init_btn, 0, wx.RIGHT, 7)
        self.edit_btn = wx.Button(panel, label="编辑 GPT 分区…")
        self.edit_btn.SetToolTip("新建、删除分区并可选 FAT32 快速格式化。整批预览，保存更改后统一写入")
        self.edit_btn.Bind(wx.EVT_BUTTON, lambda e: self.edit_gpt())
        title_row.Add(self.edit_btn, 0, wx.RIGHT, 7)
        self.repair_btn = wx.Button(panel, label="镜像 GPT 修复预检…")
        self.repair_btn.SetToolTip(
            "仅检查整份原始镜像。核对损坏侧、备份和写入范围后，才可确认修复。"
        )
        self.repair_btn.Bind(wx.EVT_BUTTON, lambda e: self.repair_gpt())
        title_row.Add(self.repair_btn, 0, wx.RIGHT, 7)
        self.snapshot_btn = wx.Button(panel, label="GPT 备份与还原…")
        self.snapshot_btn.SetToolTip("备份健康 RAW 镜像的分区表，核对差异或确认还原")
        self.snapshot_btn.Bind(wx.EVT_BUTTON, lambda e: self.gpt_snapshot())
        title_row.Add(self.snapshot_btn, 0, wx.RIGHT, 7)
        self.virtual_repair_btn = wx.Button(panel, label="选择 VHD/VHDX 预检 GPT…")
        self.virtual_repair_btn.SetToolTip(
            "需管理员权限。单独选择本机已附加、已脱机的虚拟磁盘文件，预检后可确认修复。"
        )
        self.virtual_repair_btn.Bind(wx.EVT_BUTTON, lambda e: self.repair_virtual_gpt())
        title_row.Add(self.virtual_repair_btn, 0, wx.RIGHT, 7)
        root.Add(title_row, 0, wx.EXPAND)
        split = wx.SplitterWindow(panel, style=wx.SP_LIVE_UPDATE | wx.SP_3D)
        self.sources = DeviceTree(split, self)
        self.tabs = wx.Notebook(split)
        split.SetMinimumPaneSize(160)
        split.SplitVertically(self.sources, self.tabs, 255)
        root.Add(split, 1, wx.EXPAND)

        def tab(name):
            page = wx.Panel(self.tabs)
            page.SetBackgroundColour("#f0f0f0")
            page.SetSizer(wx.BoxSizer(wx.VERTICAL))
            self.tabs.AddPage(page, name)
            return page

        info = tab("分区参数")
        self.browser = tab("浏览文件")
        sector = tab("扇区浏览")
        reports = tab("工具报告")
        self.parts = wx.ListCtrl(
            info,
            style=wx.LC_REPORT
            | wx.LC_SINGLE_SEL
            | wx.LC_HRULES
            | wx.LC_VRULES
            | wx.LC_NO_SORT_HEADER,
            size=(-1, 162),
        )
        self.parts.SetBackgroundColour("#fffef5")
        for i, (label, width) in enumerate(
            [
                ("卷标 / 分区", 145),
                ("序号", 52),
                ("文件系统", 82),
                ("容量", 105),
                ("可用空间", 105),
                ("起始扇区", 108),
                ("结束扇区", 108),
                ("扇区总数", 112),
                ("类型", 290),
            ]
        ):
            self.parts.InsertColumn(
                i,
                label,
                width=width,
                format=wx.LIST_FORMAT_RIGHT if 3 <= i <= 7 else wx.LIST_FORMAT_LEFT,
            )
        self.parts.Bind(wx.EVT_LIST_ITEM_SELECTED, self.row_selected)
        self.parts.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.jump)
        info.GetSizer().Add(self.parts, 0, wx.EXPAND)
        self.details = wx.ScrolledWindow(info, style=wx.VSCROLL)
        self.details.SetScrollRate(0, 14)
        self.details.SetBackgroundColour("#f0f0f0")
        self.details.SetSizer(wx.BoxSizer(wx.VERTICAL))
        info.GetSizer().Add(self.details, 1, wx.EXPAND)
        self.query = wx.TextCtrl(self.browser, style=wx.TE_PROCESS_ENTER)
        self.query.SetHint("路径片段 · 回车筛选整个索引")
        self.query.Bind(wx.EVT_TEXT, self.filter_rows)
        self.query.Bind(wx.EVT_TEXT_ENTER, lambda e: self.files())
        self.deleted = wx.CheckBox(self.browser, label="仅删除记录")
        self.deleted.Bind(wx.EVT_CHECKBOX, self.filter_rows)
        self.minimum = wx.TextCtrl(
            self.browser, size=(96, -1), style=wx.TE_PROCESS_ENTER
        )
        self.minimum.SetHint("最小大小 (B)")
        self.minimum.SetToolTip("按文件大小下限筛选，单位为字节，留空表示不限")
        self.minimum.SetMaxLength(19)
        self.minimum.Bind(wx.EVT_TEXT, self.filter_rows)
        self.minimum.Bind(wx.EVT_TEXT_ENTER, lambda e: self.files())
        self.read_btn = wx.Button(self.browser, label="查询全部")
        self.read_btn.Bind(wx.EVT_BUTTON, lambda e: self.files())
        self.file_cancel = wx.Button(self.browser, label="取消")
        self.file_cancel.Bind(wx.EVT_BUTTON, lambda e: self.cancel_search())
        self.file_cancel.Disable()
        line = wx.BoxSizer(wx.HORIZONTAL)
        for ctrl in (
            self.query,
            self.minimum,
            self.deleted,
            self.read_btn,
            self.file_cancel,
        ):
            line.Add(
                ctrl, int(ctrl is self.query), wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 7
            )
        self.browser.GetSizer().Add(line, 0, wx.EXPAND | wx.ALL, 6)
        actions = wx.BoxSizer(wx.HORIZONTAL)

        def action(label, fn):
            b = wx.Button(self.browser, label=label, style=wx.BU_EXACTFIT)
            b.Bind(wx.EVT_BUTTON, lambda event: fn())
            actions.Add(b, 0, wx.RIGHT, 6)
            return b

        self.advanced_btn = action("目录树与筛选…", self.advanced_search)
        self.rescan_btn = action("重新扫描", lambda: self.files(refresh=True))
        self.load_btn = action("打开索引…", self.load_index)
        self.save_btn = action("保存索引…", self.save_index)
        self.save_btn.SetToolTip(
            "保存全部目录记录，含删除文件名。将读取整个镜像校验指纹，不保存文件内容。"
        )
        self.release_btn = action("释放索引", self.release_index)
        self.release_btn.SetToolTip("仅清除会话中的目录结果，不删除已保存文件")
        actions.AddStretchSpacer()
        self.prev_btn = action(
            "上一页", lambda: self.files(skip=max(0, self.page_start - self.PAGE_SIZE))
        )
        self.next_btn = action("下一页", lambda: self.files(skip=self.page_next))
        self.browser.GetSizer().Add(actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        self.prompt = wx.StaticText(self.browser)
        self.browser.GetSizer().Add(self.prompt, 0, wx.LEFT | wx.TOP, 12)
        nav = wx.BoxSizer(wx.HORIZONTAL)
        sector.GetSizer().Add(nav, 0, wx.EXPAND | wx.ALL, 6)
        nav.Add(
            wx.StaticText(sector, label="扇区号 (LBA)  "), 0, wx.ALIGN_CENTER_VERTICAL
        )
        self.entry = wx.TextCtrl(sector, value="0", style=wx.TE_PROCESS_ENTER)
        self.entry.Bind(wx.EVT_TEXT_ENTER, lambda e: self.show_page())
        nav.Add(self.entry, 1, wx.RIGHT, 6)

        def nav_button(label, fn):
            b = wx.Button(sector, label=label)
            b.Bind(wx.EVT_BUTTON, lambda e: fn())
            nav.Add(b, 0, wx.RIGHT, 4)
            return b

        self.controls = [
            self.entry,
            nav_button("跳转", self.show_page),
            nav_button("上一扇区", lambda: self.show_page(self.lba - 1)),
            nav_button("下一扇区", lambda: self.show_page(self.lba + 1)),
            nav_button("搜索 HEX", self.find),
            self.browse,
            self.sectors,
            self.search_btn,
            self.read_btn,
            self.minimum,
            self.query,
            self.deleted,
        ]
        self.compare_btn = nav_button("比较镜像…", self.compare_images)
        self.compare_btn.SetToolTip("比较已打开镜像的字节范围、MBR 或标准 GPT 区域")
        self.stop_btn = nav_button("取消", self.cancel_search)
        self.stop_btn.Disable()

        def output(page):
            field = wx.TextCtrl(
                page, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.HSCROLL
            )
            field.SetFont(wx.Font(wx.FontInfo(10).Family(wx.FONTFAMILY_TELETYPE)))
            page.GetSizer().Add(field, 1, wx.EXPAND)
            return field

        self.output = output(sector)
        self.report = output(reports)
        self.tabs.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self.page_changed)
        self.menus()
        self.SetMinClientSize((max(952, strip.GetMinSize().width + 8), 600))
        self.Bind(wx.EVT_CLOSE, self.close)
        self.select(-1)
        if load_devices:
            self.reload()

    def menus(self):
        bar = wx.MenuBar()
        for label, items in [
            (
                "文件(&F)",
                [
                    ("打开镜像…\tCtrl+O", self.open_btn),
                    ("恢复向导…\tCtrl+R", self.wizard_btn),
                    ("打开目录索引…", self.load_btn),
                    ("退出\tAlt+F4", None),
                ],
            ),
            (
                "磁盘(&D)",
                [
                    ("刷新磁盘\tF5", self.refresh),
                    ("初始化镜像为 GPT…", self.init_btn),
                    ("SMART 健康信息", self.health),
                ],
            ),
            (
                "分区(&P)",
                [
                    ("分区参数", lambda: self.tabs.SetSelection(0)),
                    ("编辑 GPT 分区…", self.edit_btn),
                    ("统一备份核验与批量撤销…", "batch"),
                    ("写入中断诊断与恢复…", "recovery"),
                    ("撤销已保存的 GPT 编辑…", "undo"),
                    ("FAT32 快速格式化…", "format"),
                    ("镜像 GPT 修复预检…", self.repair_btn),
                    ("镜像 GPT 备份与还原…", self.snapshot_btn),
                    ("选择 VHD/VHDX 预检并修复 GPT…", self.virtual_repair_btn),
                    ("查找丢失分区…", self.lost_btn),
                    ("TestDisk 分区检测", self.detect),
                ],
            ),
            (
                "工具(&T)",
                [
                    ("AI 接入 · MCP 配置…", self.mcp_config),
                    ("搜索扇区…\tCtrl+F", self.search_btn),
                    ("比较镜像…", self.compare_btn),
                    ("文件特征深度扫描…\tCtrl+D", self.deep_btn),
                    ("PhotoRec 恢复文件…", self.photo),
                ],
            ),
            (
                "查看(&V)",
                [
                    ("浏览文件", self.browse),
                    ("扇区浏览", self.sectors),
                    ("工具报告", lambda: self.tabs.SetSelection(3)),
                ],
            ),
            (
                "帮助(&H)",
                [
                    (
                        "检查内置 smartctl…",
                        self.check_smartctl,
                    ),
                    (
                        "关于 OpenDisk",
                        lambda: wx.MessageBox(
                            "OpenDisk 1.11.0.dev0\n"
                            "© 2026 Wenbo-Zhong 和 OpenDisk 贡献者\n"
                            "可按 GNU GPL 第 3 版（GPL-3.0-only）修改和再分发，无担保。\n"
                            "许可全文见 LICENSE，第三方组件保留各自许可。\n"
                            "https://github.com/Wenbo-Zhong/OpenDisk\n\n"
                            "内置 smartctl 7.5（GPL-2.0-or-later）。\n"
                            "实体盘只读。本机 RAW 镜像支持 GPT 初始化、编辑、快照和还原。\n"
                            "支持核验统一备份。含 FAT32 格式化的批次需凭据和完整镜像核对通过才可撤销。\n"
                            "分区编辑、初始化或格式化中断后，可用原备份和本机日志诊断，预览后确认恢复。\n"
                            "原始镜像和已附加、已脱机的独立 VHD/VHDX\n"
                            "可在本机确认后修复单侧 GPT。虚拟磁盘修复需要管理员权限。",
                            "关于 OpenDisk",
                            parent=self,
                        ),
                    ),
                ],
            ),
        ]:
            menu = wx.Menu()
            for name, target in items:
                item = menu.Append(wx.ID_ANY, name)
                if isinstance(target, str):
                    self.Bind(
                        wx.EVT_UPDATE_UI,
                        lambda e, action=target: e.Enable(self.can_disk_action(action)), item,
                    )
                    self.Bind(wx.EVT_MENU, lambda e, action=target: self.disk_action(action), item)
                elif isinstance(target, wx.Button):
                    self.Bind(
                        wx.EVT_UPDATE_UI,
                        lambda e, b=target: e.Enable(b.IsEnabled()),
                        item,
                    )
                    self.Bind(
                        wx.EVT_MENU,
                        lambda e, b=target: b.GetEventHandler().ProcessEvent(
                            wx.CommandEvent(wx.EVT_BUTTON.typeId, b.GetId())
                        )
                        if b.IsEnabled()
                        else None,
                        item,
                    )
                else:
                    self.Bind(
                        wx.EVT_MENU,
                        lambda e, fn=target: fn() if fn else self.Close(),
                        item,
                    )
            bar.Append(menu, label)
        self.SetMenuBar(bar)

    def mcp_config(self):
        from .client_config import client_config

        disk = self.disk
        with wx.Dialog(
            self, title="AI 接入   ·   本地 MCP 配置", size=(630, 440)
        ) as dialog:
            root = wx.BoxSizer(wx.VERTICAL)
            dialog.SetSizer(root)
            hint = wx.StaticText(
                dialog,
                label="将下方配置合并到客户端，由客户端启动服务。默认只读本机设备和卷信息。\n选中镜像后，客户端可读取该镜像的全部扇区、文件名及内容。仅连接可信客户端。",
            )
            root.Add(hint, 0, wx.ALL, 12)
            allow = wx.CheckBox(
                dialog,
                label="允许读取当前镜像"
                if disk and disk.path
                else "允许读取当前镜像（请先打开镜像）",
            )
            allow.Enable(bool(disk and disk.path))
            root.Add(allow, 0, wx.LEFT | wx.BOTTOM, 12)
            use_index = wx.CheckBox(
                dialog, label="同时允许加载当前目录索引（会校验整个镜像）"
            )
            use_index.Disable()
            root.Add(use_index, 0, wx.LEFT | wx.BOTTOM, 12)
            fmt = wx.Choice(dialog, choices=["通用 JSON", "Codex TOML"])
            fmt.SetSelection(0)
            root.Add(fmt, 0, wx.LEFT | wx.BOTTOM, 12)
            code = wx.TextCtrl(
                dialog, style=wx.TE_READONLY | wx.TE_MULTILINE | wx.HSCROLL
            )
            root.Add(code, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
            buttons = wx.BoxSizer(wx.HORIZONTAL)
            copy = wx.Button(dialog, label="复制配置")
            buttons.Add(copy, 0, wx.RIGHT, 8)
            buttons.Add(wx.Button(dialog, wx.ID_CANCEL, "关闭"))
            root.Add(buttons, 0, wx.ALL | wx.ALIGN_RIGHT, 12)

            def render(event=None):
                use_index.Enable(bool(allow.IsChecked() and self.index_path))
                code.SetValue(
                    client_config(
                        disk if allow.IsChecked() else None,
                        toml=fmt.GetSelection() == 1,
                        index_path=self.index_path
                        if use_index.IsEnabled() and use_index.IsChecked()
                        else None,
                        part=self.part_index + 1 if self.part_index >= 0 else None,
                    )
                )
                copy.SetLabel("复制配置")

            def to_clipboard(event):
                if wx.TheClipboard.Open():
                    try:
                        if wx.TheClipboard.SetData(wx.TextDataObject(code.GetValue())):
                            wx.TheClipboard.Flush()
                            copy.SetLabel("已复制")
                    finally:
                        wx.TheClipboard.Close()

            fmt.Bind(wx.EVT_CHOICE, render)
            allow.Bind(wx.EVT_CHECKBOX, render)
            use_index.Bind(wx.EVT_CHECKBOX, render)
            copy.Bind(wx.EVT_BUTTON, to_clipboard)
            render()
            dialog.ShowModal()

    def close(self, event):
        if self.repair_dialog and event.CanVeto():
            if self.repair_dialog.pending or getattr(self.repair_dialog, "has_draft", False):
                event.Veto()
                return
        self.closed = True
        self.sources.updating = True
        self.cancel_search()
        self.pool.shutdown(wait=False)
        event.Skip()

    def job(self, work, callback, scoped=True, button=None):
        if scoped:
            self.ticket += 1
        ticket = self.ticket
        if button:
            button.Disable()
        self.SetStatusText("读取中…")

        def finish(future):
            if self.closed:
                return
            if button:
                button.Enable()
            if scoped and ticket != self.ticket:
                return
            self.SetStatusText("就绪")
            try:
                result = future.result()
            except CancelledError:
                self.SetStatusText("任务已取消")
                return
            except Exception as exc:
                wx.MessageBox(str(exc), "操作未完成", wx.OK | wx.ICON_WARNING, self)
                return
            callback(result)

        def done(future):
            if not self.closed:
                wx.CallAfter(finish, future)

        keys = resources(self.disk, self.disks) if scoped else ()
        task = self.pool.submit(work, keys)
        task.add_done_callback(done)
        return task

    def reload(self):
        def populate(result):
            devices, self.notice = result
            self.disks = devices + [d for d in self.disks if d.path]
            self.sources.rebuild()
            index = next((i for i, d in enumerate(self.disks) if d is self.disk), 0)
            if self.disk and self.disk.path:
                self.index = index
                self.sources.mark(index, self.part_index)
                self.graph.sync()
                self.SetStatusText(self.disk.warning or "设备列表已刷新")
                return
            self.select(index if self.disks else -1)

        self.job(backend.inventory, populate, False, self.refresh)

    def open_image(self):
        with wx.FileDialog(
            self,
            "打开原始镜像",
            wildcard="原始镜像|*.img;*.dd;*.raw|所有文件|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            path = dialog.GetPath()
        sector = (None, 512, 4096)[self.geometry_choice.GetSelection()]

        def add(d):
            self.disks.append(d)
            self.sources.rebuild()
            self.select(len(self.disks) - 1)

        self.job(
            lambda: partition_map.open_for_display(path, sector),
            add,
            False,
            self.open_btn,
        )

    def select(self, index, part=-1, *, read_first=True):
        self.index = index
        d = self.disk = self.disks[index] if index >= 0 else None
        self.syncing = True
        self.output.Clear()
        self.report.Clear()
        self.parts.DeleteAllItems()
        self.tabs.ChangeSelection(0)
        for ctrl in [
            *self.controls,
            self.detect,
            self.photo,
            self.lost_btn,
            self.wizard_btn,
            self.deep_btn,
        ]:
            ctrl.Enable(bool(d and d.path))
        self.health.Enable(bool(d and d.number is not None))
        if d:
            head = [
                device_name(d),
                d.style if not d.volume else d.volume.filesystem,
                d.bus,
                f"容量: {size(d.size)}",
                f"{d.size:,} 字节",
            ]
            if d.sector:
                head.extend(
                    [f"扇区大小: {d.sector} B", f"总扇区数: {d.size // d.sector:,}"]
                )
            self.title.SetLabelText("    ".join(s for s in head if s))
            self.report.SetValue(
                d.warning or (self.notice if not d.path else "") or "暂无工具报告"
            )
            for i, p in enumerate(d.parts or [d]):
                space = partition_map.usage(p)
                start = p.offset if d.parts else 0
                sector = d.sector if d.parts or d.path else None
                label = partition_map.caption(p)
                self.parts.InsertItem(i, label)
                self.parts.SetItemTextColour(i, partition_map.color(p))
                if i % 2:
                    self.parts.SetItemBackgroundColour(i, "#fffaf5")
                values = [
                    str(i + 1) if d.parts else "—",
                    partition_map.filesystem(p) or "—",
                    size(p.size),
                    size(space.free if space else None),
                    str(start // sector) if sector else "—",
                    str((start + p.size - 1) // sector) if sector and p.size else "—",
                    str(p.size // sector) if sector else "—",
                    p.kind if d.parts else d.style,
                ]
                for j, s in enumerate(values, 1):
                    self.parts.SetItem(i, j, s)
        else:
            self.title.SetLabel("请选择设备或打开镜像")
        self.syncing = False
        self.graph.sync()
        self.focus_part(part)
        if read_first and d and d.path and part < 0:
            self.show_page(0)

    def row_selected(self, event):
        if not self.syncing and self.disk:
            i = event.GetIndex() if self.disk.parts else -1
            if i != self.part_index:
                self.focus_part(i)

    def focus_part(self, i, *, gap=None):
        self.cancel_search()
        self.ticket += 1
        self.part_index = i
        self.gap = gap
        self.last_hit = None
        d = self.disk
        if gap and self.tabs.GetSelection() != 2:
            self.tabs.ChangeSelection(0)
        self.graph.Refresh()
        self.release_index()
        self.syncing = True
        old = self.parts.GetFirstSelected()
        row = i if d and d.parts else 0
        if old >= 0 and old != row:
            self.parts.Select(old, False)
        if d:
            self.sources.mark(self.index, i)
            if row >= 0:
                self.parts.Select(row)
                self.parts.EnsureVisible(row)
        self.syncing = False
        self.parameters()
        start = gap.start if gap else (d.parts[i].offset if d and i >= 0 else 0)
        self.lba = start // d.sector if d and d.sector else 0
        self.entry.ChangeValue(str(self.lba))
        self.output.Clear()
        if gap:
            self.SetStatusText(
                f"{gap.label}区域   ·   字节 {gap.start:,} – {gap.end - 1:,}   ·   {size(gap.length)}"
            )
        elif d and d.path:
            self.SetStatusText(d.warning or "只读浏览   ·   " + str(d.path))
        else:
            self.SetStatusText(
                (d.warning if d else "") or self.notice.split("\n")[0] or "就绪"
            )
        if self.tabs.GetSelection() == 2:
            self.sector_tab()
        elif self.tabs.GetSelection() == 1 and d and d.path and (i >= 0 or not d.parts):
            self.files()

    def parameters(self):
        d = self.disk
        box = self.details.GetSizer()
        self.details.Freeze()
        box.Clear(True)

        def section(lines):
            grid = wx.FlexGridSizer(cols=4, vgap=3, hgap=8)
            grid.AddGrowableCol(1)
            grid.AddGrowableCol(3)
            for pair in lines:
                for k, val in enumerate(pair):
                    label = wx.StaticText(
                        self.details,
                        style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE if k % 2 else 0,
                    )
                    label.SetLabelText(
                        str(val) if val is not None and val != "" else "—"
                    )
                    label.SetForegroundColour("#1437a9" if k % 2 else "#12316b")
                    label.SetMinSize((75 if k % 2 else 104, 18))
                    if k % 2:
                        label.SetToolTip(label.GetLabel())
                    grid.Add(label, 0, wx.EXPAND)
            box.Add(grid, 0, wx.EXPAND | wx.ALL, 7)
            box.Add(wx.StaticLine(self.details), 0, wx.EXPAND)

        if d:
            p = d.parts[self.part_index] if self.part_index >= 0 else None
            gap = self.gap
            v = None if gap else (p or d).volume
            total = gap.length if gap else (p or d).size
            space = partition_map.usage(p or d) if v else None
            used = f"{size(space.used)}  ({space.percent})" if space else None
            free = size(space.free) if space else None
            sector = d.sector
            start = gap.start if gap else (p.offset if p else 0)
            section(
                [
                    (
                        "区域类型" if gap else "文件系统类型",
                        (("扩展分区内 · " if gap.extended else "") + gap.label)
                        if gap
                        else partition_map.filesystem(p or d),
                        "卷标",
                        v.label if v else None,
                    ),
                    ("总容量", size(total), "总字节数", f"{total:,}"),
                    ("已用空间", used, "可用空间", free),
                ]
            )
            section(
                [
                    (
                        "起始扇区号",
                        start // sector if sector else None,
                        "结束扇区号",
                        (start + total - 1) // sector if sector and total else None,
                    ),
                    (
                        "总扇区数",
                        total // sector if sector else None,
                        "每扇区字节数",
                        sector or None,
                    ),
                    (
                        "起始字节偏移",
                        start if sector else None,
                        "4K 对齐",
                        ("已对齐" if start % 4096 == 0 else "未对齐") if p else None,
                    ),
                ]
            )
            section(
                [
                    (
                        "设备名称",
                        d.name,
                        "设备类型",
                        "镜像文件"
                        if d.path
                        else "物理磁盘"
                        if d.number is not None
                        else "逻辑卷",
                    ),
                    (
                        "分区表类型",
                        d.style if d.path or d.style in ("MBR", "GPT") else None,
                        "接口类型",
                        d.bus,
                    ),
                    (
                        "分区名称",
                        p.name if p else None,
                        "分区类型",
                        p.kind if p else None,
                    ),
                    (
                        "挂载路径",
                        ", ".join(v.mounts) if v else None,
                        "物理扇区大小",
                        d.physical_sector,
                    ),
                ]
            )
            if d.gpt_health:

                def state(value):
                    return (
                        "通过"
                        if value is True
                        else "失败"
                        if value is False
                        else "未检查"
                    )

                h = d.gpt_health
                for key, title in (("primary", "GPT 主表"), ("backup", "GPT 备份表")):
                    copy = h[key]
                    section(
                        [
                            (
                                title,
                                "布局有效" if copy["layout_valid"] else "布局无效",
                                "签名",
                                state(copy["signature"]),
                            ),
                            (
                                "表头 CRC",
                                state(copy["header_crc"]),
                                "分区项 CRC",
                                state(copy["array_crc"]),
                            ),
                        ]
                    )
                section(
                    [
                        (
                            "GPT 双表一致",
                            state(h["mirror_agreement"]),
                            "布局来源",
                            {
                                "both": "双表",
                                "primary": "主表",
                                "backup": "备份表",
                                None: "未采用",
                            }[h["layout_source"]],
                        )
                    ]
                )
            hint = d.warning or (str(d.path) if d.path else self.notice.split("\n")[0])
            if hint:
                status = wx.StaticText(self.details, style=wx.ST_ELLIPSIZE_END)
                status.SetLabelText(hint)
                status.SetForegroundColour("#984608" if d.warning else "#425676")
                status.SetToolTip(hint)
                box.Add(status, 0, wx.EXPAND | wx.ALL, 7)
        self.details.Layout()
        self.details.FitInside()
        self.details.Scroll(0, 0)
        self.details.Thaw()

    def jump(self, event):
        if self.disk.path:
            self.sector_tab()

    def page_changed(self, event):
        if event.GetSelection() == 2:
            self.sector_tab()
        elif (
            event.GetSelection() == 1
            and not self.records
            and self.disk
            and self.disk.path
            and (not self.disk.parts or self.part_index >= 0)
        ):
            self.files()
        event.Skip()

    def sector_tab(self):
        if not self.disk or not self.disk.path:
            self.output.SetValue("仅支持原始镜像，请先打开镜像文件。")
            return
        self.tabs.ChangeSelection(2)
        self.show_page(self.lba)

    def show_region_sector(self, offset):
        if self.disk and self.disk.path:
            self.tabs.ChangeSelection(2)
            self.show_page(offset // self.disk.sector)

    def compare_images(self):
        from .compare_dialog import CompareDialog

        if self.compare_dialog or self.candidate or not compare.eligible(self.disk):
            return
        self.cancel_search()
        with CompareDialog(self) as dialog:
            self.compare_dialog = dialog
            try:
                if dialog.ShowModal() != wx.ID_OK or not dialog.jump:
                    return
                disk, offset = dialog.jump
            finally:
                dialog.cancel()
                self.compare_dialog = None
        if self.disk is not disk:
            index = next((i for i, d in enumerate(self.disks) if d is disk), None)
            if index is None:
                self.SetStatusText("镜像已关闭，请重新打开并比较。")
                return
            self.select(index, read_first=False)
        self.last_hit = None
        self.tabs.ChangeSelection(2)
        self.show_page(offset // disk.sector, hit=offset)

    def can_edit_gpt(self):
        d = self.disk
        return bool(
            compare.eligible(d) and not self.candidate and d.style == "GPT"
            and d.gpt_health and d.gpt_health.get("mirror_agreement") is True
        )

    def edit_gpt(self, region=None):
        from .gpt_edit_dialog import EditDialog

        if self.repair_dialog or not self.can_edit_gpt():
            return
        self.cancel_search()
        self.show_gpt_dialog(EditDialog(self, region))

    def can_disk_action(self, action, region=None):
        from . import gpt_edit, gpt_init

        d = self.disk
        if not compare.eligible(d) or self.candidate:
            return False
        if action == "recovery":
            # An interrupted write can leave both GPT copies unusable.
            return True
        if action == "init":
            return d.style == "RAW" and not d.parts and d.path.suffix.casefold() in gpt_init.SUFFIXES
        if not self.can_edit_gpt():
            return False
        if action in ("undo", "batch"):
            return True
        if action != "format":
            return False
        types = (gpt_edit.TYPES["basic"], gpt_edit.TYPES["esp"])
        if region is None:
            return any(p.kind in types for p in d.parts)
        i = region.index
        if i is None or not 0 <= i < len(d.parts):
            return False
        p = d.parts[i]
        return p.kind in types and (region.start, region.length) == (p.offset, p.size)

    def disk_action(self, action, region=None):
        from .disk_actions_dialog import DiskActionDialog

        if self.repair_dialog or not self.can_disk_action(action, region):
            return
        self.cancel_search()
        key = self.disk.identity[:2]
        receipts = {"undo": self.undo_receipts, "batch": self.batch_receipts}
        receipt = receipts.get(action, {}).get(key)
        dialog = DiskActionDialog(self, action, region=region, receipt=receipt)
        self.show_gpt_dialog(dialog)
        if dialog.result:
            self.undo_receipts.pop(key, None)
            self.batch_receipts.pop(key, None)

    def can_review_gpt(self):
        d = self.disk
        return bool(
            d
            and d.path
            and d.path.suffix.casefold() not in (".vhd", ".vhdx")
            and d.number is None
            and d.gpt_health
            and not isinstance(d, image.CandidateDisk)
            and not self.candidate
        )

    def repair_gpt(self):
        if self.repair_dialog or not self.can_review_gpt():
            return
        self.cancel_search()
        self.review_gpt()

    def repair_virtual_gpt(self):
        if self.repair_dialog:
            return
        with wx.FileDialog(
            self,
            "选择本机已附加、已脱机的虚拟磁盘文件（需管理员权限）",
            wildcard="虚拟磁盘 (*.vhd, *.vhdx)|*.vhd;*.vhdx",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_NO_FOLLOW,
        ) as picker:
            if picker.ShowModal() != wx.ID_OK:
                return
            path = picker.GetPath()
        if path:
            self.review_gpt(vhd_path=path)

    def review_gpt(self, *, vhd_path=None):
        from .gpt_repair_dialog import GPTRepairDialog

        self.show_gpt_dialog(GPTRepairDialog(self, vhd_path=vhd_path))

    def gpt_snapshot(self):
        from .gpt_snapshot_dialog import SnapshotDialog

        if self.repair_dialog or self.candidate or not compare.eligible(self.disk):
            return
        self.cancel_search()
        self.show_gpt_dialog(SnapshotDialog(self))

    def show_gpt_dialog(self, window):
        with window as dialog:
            self.repair_dialog = dialog
            try:
                dialog.ShowModal()
            finally:
                self.repair_dialog = None

    def refresh_repaired_image(self, original, updated):
        # Remove every stale view, including duplicate opens of the same file.
        self.disks = [
            d
            for d in self.disks
            if d.path != original.path
            and not (
                d.identity
                and original.identity
                and d.identity[:2] == original.identity[:2]
            )
        ]
        index = -1
        if updated:
            index = min(self.index, len(self.disks))
            self.disks.insert(index, updated)
        self.sources.rebuild()
        self.select(index)

    def deep_scan(self, region=None):
        from .deep_dialog import DeepDialog

        if not self.disk or not self.disk.path:
            return
        self.cancel_search()
        with DeepDialog(self) as dialog:
            region = region or self.gap
            if region:
                dialog.start.SetValue(str(region.start))
                dialog.end.SetValue(str(region.end))
            self.deep_dialog = dialog
            try:
                dialog.ShowModal()
            finally:
                dialog.cancel()
                self.deep_dialog = None

    def recovery_wizard(self):
        from .wizard_dialog import RecoveryDialog

        if not self.disk or not self.disk.path:
            return
        self.cancel_search()
        with RecoveryDialog(self) as dialog:
            self.wizard_dialog = dialog
            try:
                if dialog.ShowModal() == wx.ID_OK and dialog.scan:
                    dialog.transfer()
            finally:
                dialog.release()
                self.wizard_dialog = None

    def find_volumes(self, region=None):
        from .discovery_dialog import DiscoveryDialog

        if not self.disk or not self.disk.path:
            return
        self.cancel_search()
        with DiscoveryDialog(self) as dialog:
            region = region or self.gap
            if region:
                dialog.start.SetValue(str(region.start))
                dialog.end.SetValue(str(region.end))
            self.discovery_dialog = dialog
            try:
                if dialog.ShowModal() == wx.ID_OK and dialog.selected:
                    self.tabs.ChangeSelection(1)
                    self.files(candidate=dialog.selected)
            finally:
                dialog.cancel()
                self.discovery_dialog = None

    def browse_files(self):
        if self.gap and not self.candidate:
            self.SetStatusText("所选间隙没有可直接浏览的分区，请先查找丢失分区。")
            return
        self.tabs.ChangeSelection(1)
        if not self.records:
            self.files()

    def show_page(self, lba=None, hit=None):
        d = self.disk
        try:
            if lba is None:
                lba = int(self.entry.GetValue())
            if not 0 <= lba * d.sector < d.size:
                raise ValueError
        except ValueError:
            self.SetStatusText("请输入镜像范围内的十进制 LBA")
            return
        self.cancel_search()
        if hit is None:
            self.last_hit = None
        self.lba = lba
        self.entry.ChangeValue(str(lba))
        self.output.Clear()

        def display(data):
            self.output.SetValue(data)
            if hit is not None:
                within = hit % d.sector
                row, col = divmod(within, 16)
                line = self.output.GetLineText(row)
                begin = self.output.XYToPosition(line.index("  ") + 2 + 3 * col, row)
                self.output.SetSelection(begin, begin + 2)
                self.output.ShowPosition(begin)
                self.SetStatusText(
                    f"定位   字节 {hit}   ·   LBA {lba} + {within}   {d.warning}"
                )
                return
            self.SetStatusText(
                d.warning or f"只读浏览   ·   LBA {lba} / {(d.size - 1) // d.sector}"
            )

        self.job(lambda: image.page(d, lba), display)

    def cancel_search(self):
        if self.search_stop:
            self.search_stop.set()
            self.search_future.cancel()
            self.search_future = None
            self.search_stop = None
            self.SetStatusText("任务已取消")
            self.stop_btn.Disable()
            self.file_cancel.Disable()
            if not self.records:
                self.prompt.SetLabel("点击「重新扫描」读取目录，或打开已保存的索引。")

    def find(self):
        self.tabs.ChangeSelection(2)
        d = self.disk
        default = self.last_hit[0].hex(" ") if self.last_hit else ""
        text = wx.GetTextFromUser(
            "从当前扇区开始查找。重复相同内容查找下一处。",
            "搜索十六进制",
            default,
            self,
        )
        if not text:
            return
        try:
            pattern = bytes.fromhex(text)
            if not 1 <= len(pattern) <= 4096:
                raise ValueError
        except ValueError:
            wx.MessageBox("请输入 1 到 4096 个十六进制字节，例如 45 46 49", "输入错误")
            return
        start = self.lba * d.sector
        if self.last_hit and pattern == self.last_hit[0]:
            start = self.last_hit[1] + 1
        self.cancel_search()
        stop = self.search_stop = Event()
        self.stop_btn.Enable()
        last = -1

        def report(pos, total):
            nonlocal last
            percent = 100 * pos // total
            if percent != last and not self.closed:
                last = percent
                wx.CallAfter(update, percent)

        def update(percent):
            if not self.closed and self.search_stop is stop:
                self.SetStatusText(f"搜索中   {percent}%")

        def found(hit):
            if stop.is_set():
                self.SetStatusText("搜索已取消")
            elif hit is None:
                self.SetStatusText("已到镜像末尾，未找到匹配")
            else:
                self.last_hit = pattern, hit
                self.show_page(hit // d.sector, hit)

        self.scan(
            lambda: image.search(d, pattern, start, cancel=stop, progress=report),
            found,
            stop,
        )

    def scan(self, work, callback, stop):
        def cleanup():
            if not self.closed and self.search_stop is stop:
                self.search_stop = self.search_future = None
                self.stop_btn.Disable()
                self.file_cancel.Disable()
                if not self.records:
                    self.prompt.SetLabel(
                        "点击「重新扫描」读取目录，或打开已保存的索引。"
                    )

        self.search_future = self.job(work, callback)
        self.search_future.add_done_callback(
            lambda _: None if self.closed else wx.CallAfter(cleanup)
        )

    def update_index_actions(self):
        ready = self.directory_index is not None
        self.repair_btn.Enable(self.can_review_gpt())
        self.snapshot_btn.Enable(compare.eligible(self.disk) and not self.candidate)
        blank = self.can_disk_action("init")
        self.init_btn.Enable(blank)
        if self.init_btn.IsShown() != blank:
            self.init_btn.Show(blank)
            self.edit_btn.Show(not blank)
            self.init_btn.Parent.Layout()
        self.edit_btn.Enable(self.can_edit_gpt())
        self.compare_btn.Enable(compare.eligible(self.disk) and not self.candidate)
        self.browse.Enable(
            bool(self.disk and self.disk.path and (not self.gap or self.candidate))
        )
        selected = bool(
            self.disk
            and self.disk.path
            and (not self.disk.parts or self.part_index >= 0)
        )
        self.load_btn.Enable(selected and not self.candidate)
        self.rescan_btn.Enable(bool(selected or self.candidate))
        self.save_btn.Enable(ready and not self.candidate)
        self.release_btn.Enable(ready)
        self.advanced_btn.Enable(ready)
        active = self.options != search.FileQuery()
        self.advanced_btn.SetLabel("目录树与筛选 ●" if active else "目录树与筛选…")
        self.advanced_btn.SetToolTip(
            "当前范围 "
            + (self.options.parent or "全部记录")
            + "，点击查看或重置组合条件"
            if active
            else "在当前索引中逐级浏览，按名称、扩展名、大小和修改日期组合查询及排序"
        )
        matches = ready and self.applied_filters == self.filters()
        self.prev_btn.Enable(matches and self.page_start > 0)
        self.next_btn.Enable(matches and self.page_next is not None)

    def filters(self):
        return (
            self.query.GetValue(),
            self.deleted.IsChecked(),
            self.minimum.GetValue().strip(),
            self.options,
        )

    def filter_rows(self, event):
        if self.records:
            self.records.populate()
            self.update_index_actions()

    def clear_records(self):
        if self.records:
            self.records.reset_preview()
            self.records.Destroy()
            self.records = None
        self.prompt.SetLabel(
            "请选择镜像分区后扫描目录，或打开已保存的索引。"
            if self.disk and self.disk.path
            else "文件浏览仅支持原始镜像，请先打开镜像文件。"
        )
        self.prompt.Show()
        self.browser.Layout()

    def release_index(self):
        self.cancel_search()
        self.ticket += 1
        self.candidate = None
        self.tabs.SetPageText(1, "浏览文件")
        self.directory_index = self.index_path = None
        self.export_entries = {}
        self.page_start, self.page_next = 0, None
        self.options = search.FileQuery()
        self.applied_filters = None
        self.clear_records()
        self.update_index_actions()

    def index_job(self, work, show, message):
        self.cancel_search()
        stop = self.search_stop = Event()
        self.file_cancel.Enable()
        if not self.records:
            self.prompt.SetLabel(message)
            self.browser.Layout()

        def report(label, n):
            if not self.closed and self.search_stop is stop:
                self.SetStatusText(f"{label}   {n:,}")

        def progress(label, n):
            if not stop.is_set():
                wx.CallAfter(report, label, n)

        self.scan(
            lambda: work(stop, progress),
            lambda r: None if stop.is_set() else show(r),
            stop,
        )
        self.SetStatusText(message)

    def load_index(self, path=None):
        if not self.load_btn.IsEnabled():
            return
        if path is None:
            with wx.FileDialog(
                self,
                "打开当前镜像和分区的索引 · 将核对整个镜像",
                wildcard="OpenDisk 目录索引 (*.odix)|*.odix|所有文件|*.*",
                style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
            ) as dialog:
                if dialog.ShowModal() != wx.ID_OK:
                    return
                path = dialog.GetPath()
        self.tabs.ChangeSelection(1)
        self.files(load=path)

    def save_index(self, path=None):
        result = self.directory_index
        if result is None or self.candidate:
            return
        if path is None:
            with wx.FileDialog(
                self,
                "保存全部目录记录（包含删除文件名）· 仅新建",
                defaultFile=self.disk.path.name + ".odix",
                wildcard="OpenDisk 目录索引 (*.odix)|*.odix",
                style=wx.FD_SAVE,
            ) as dialog:
                if dialog.ShowModal() != wx.ID_OK:
                    return
                path = dialog.GetPath()
        disk, part = self.disk, self.records.part

        def show(seconds):
            self.index_path = str(path)
            self.SetStatusText(
                f"已保存 {result.info['records']:,} 项   镜像校验 {seconds:.3f} 秒   {path}"
            )

        self.index_job(
            lambda stop, progress: index_file.save(
                result, disk, part, path, cancel=stop, progress=progress
            ),
            show,
            "正在校验整个镜像并保存索引…",
        )

    def advanced_search(self):
        if not self.directory_index:
            return
        self.cancel_search()
        with SearchDialog(self) as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.files(options=dialog.result)

    def files(self, *, skip=0, refresh=False, load=None, options=None, candidate=None):
        d = candidate or self.candidate or self.disk
        if not d or not d.path or (d.parts and self.part_index < 0):
            return
        part = self.part_index + 1 if d.parts and self.part_index >= 0 else None
        query, deleted, raw, current_options = self.filters()
        if candidate:
            query, deleted, raw, current_options = "", False, "", search.FileQuery()
        options = options or current_options
        filters = query, deleted, raw, options
        try:
            if raw and not raw.isdecimal():
                raise ValueError
            minimum = int(raw or "0")
            catalog.validate_page(skip, self.PAGE_SIZE, minimum)
        except ValueError:
            wx.MessageBox(
                "最小大小应为 0 至 9223372036854775807 的字节数。",
                "无法查询",
                parent=self,
            )
            return
        try:
            options.validate_size(minimum)
        except ValueError as exc:
            wx.MessageBox(str(exc), "无法查询", parent=self)
            return
        current = None if refresh or candidate else self.directory_index

        def work(stop, progress):
            result = current
            if load is not None:
                result = index_file.load(d, part, load, cancel=stop, progress=progress)
            elif result is None:
                result = catalog.scan(d, part, cancel=stop, progress=progress)
            page = result.page(
                d,
                part,
                deleted=deleted,
                contains=query,
                minimum=minimum,
                options=options,
                details=True,
                skip=skip,
                limit=self.PAGE_SIZE,
                cancel=stop,
            )
            return result, page

        def show(data):
            result, page = data
            self.clear_records()
            if candidate:
                self.candidate = candidate
                self.tabs.SetPageText(1, "候选卷 · 只读")
                self.query.ChangeValue("")
                self.minimum.ChangeValue("")
                self.deleted.SetValue(False)
            if result is not self.directory_index:
                self.export_entries = {}
                self.index_path = str(load) if load is not None else None
            self.directory_index = result
            self.page_start, self.page_next = skip, page["next_skip"]
            self.options = options
            self.applied_filters = filters
            self.prompt.Hide()
            self.records = RecordsPanel(self.browser, page, part)
            self.browser.GetSizer().Add(self.records, 1, wx.EXPAND)
            self.update_index_actions()
            self.browser.Layout()
            info = result.info
            source = "已加载索引" if result.loaded else "内存索引"
            label = f"{info['filesystem']}   {source} {info['records']:,} 项   元数据 {info['metadata_bytes']:,} B   异常 {info['invalid']:,} 项"
            if options != search.FileQuery():
                label = f"组合查询  {options.parent or '全部范围'}   " + label
            if load is not None:
                label += f"   镜像校验 {result.fingerprint_seconds:.3f} 秒"
            self.SetStatusText(label)

        message = (
            "正在校验索引和镜像…"
            if load is not None
            else ("正在查询索引…" if current else "正在扫描目录…")
        )
        self.index_job(work, show, message)

    def show_report(self, text):
        self.report.SetValue(text)
        self.tabs.ChangeSelection(3)

    def check_smartctl(self):
        def show(info):
            self.show_report(
                f"内置 smartctl {info['version']} r{info['revision']} · Windows x64\n"
                f"程序和设备数据库校验通过，版本自检成功。未访问设备。\n"
                f"许可 {info['license']}，对应源码见便携包 sources 目录。\n\n"
                + json.dumps(info, ensure_ascii=False, indent=2)
            )

        self.job(backend.smartctl_info, show, scoped=False)

    def smart(self):
        n = self.disk.number
        self.job(
            lambda: json.dumps(backend.smart(n), ensure_ascii=False, indent=2),
            self.show_report,
        )

    def testdisk(self):
        self.cancel_search()
        path = self.disk.path
        self.job(lambda: backend.list_image(path), self.show_report)

    def export(self):
        path = self.disk.path
        with wx.DirDialog(self, "选择导出位置，建议使用另一块物理盘") as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            dest = dialog.GetPath()
        if (
            wx.MessageBox(
                f"将启动独立的 PhotoRec 交互进程，并在以下目录新建输出文件夹。\n{dest}\n继续？",
                "导出镜像中的文件",
                wx.YES_NO | wx.NO_DEFAULT,
                self,
            )
            == wx.YES
        ):
            self.job(
                lambda: backend.recover(path, dest),
                lambda result: wx.MessageBox(f"PhotoRec 已启动，输出目录\n{result[1]}"),
                False,
            )


def launch():
    app = wx.App(False)
    frame = Frame()
    frame.Show()
    app.MainLoop()
