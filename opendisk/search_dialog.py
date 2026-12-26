"""Lazy folder picker and advanced criteria for the currently open Scan."""

from threading import Event

import wx

from . import search


class SearchDialog(wx.Dialog):
    PAGE_SIZE = 100

    def __init__(self, frame):
        super().__init__(
            frame,
            title="目录树与组合搜索",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.stop = Event()
        self.frame = frame
        self.scan = frame.directory_index
        self.disk = frame.records.disk
        self.part = frame.records.part
        self.result = None
        self.fields = {}
        self.choices = {}
        self.loading = set()
        root = wx.BoxSizer(wx.VERTICAL)
        body = wx.BoxSizer(wx.HORIZONTAL)
        left = wx.BoxSizer(wx.VERTICAL)
        left.Add(
            wx.StaticText(self, label="展开目录浏览索引，单击选择搜索范围"),
            0,
            wx.BOTTOM,
            6,
        )
        self.tree = t = wx.TreeCtrl(
            self, size=(278, 330), style=wx.TR_DEFAULT_STYLE | wx.TR_SINGLE
        )
        self.all = t.AddRoot("全部记录", data=("", "all"))
        self.root = t.AppendItem(self.all, "/  根目录", data=("/", "linked"))
        t.SetItemHasChildren(self.root)
        if self.scan.info["filesystem"] == "NTFS":
            self.orphans = t.AppendItem(
                self.all, "未关联记录", data=(search.ORPHANS, "unlinked")
            )
            t.SetItemHasChildren(self.orphans)
        t.Expand(self.all)
        left.Add(t, 1, wx.EXPAND)
        self.status = wx.StaticText(self, label="目录按名称排序，每批最多 100 项")
        left.Add(self.status, 0, wx.TOP, 5)
        body.Add(left, 1, wx.EXPAND | wx.RIGHT, 16)
        grid = wx.FlexGridSizer(cols=2, vgap=6, hgap=10)
        grid.AddGrowableCol(1)

        def field(key, label, choices=None, length=256):
            grid.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            if choices:
                ctrl = wx.Choice(self, choices=list(choices.values()))
                self.choices[key] = list(choices)
            else:
                ctrl = wx.TextCtrl(self, size=(235, -1))
                ctrl.SetMaxLength(length)
                if key.startswith("modified_"):
                    ctrl.SetHint("YYYY-MM-DD")
            self.fields[key] = ctrl
            grid.Add(ctrl, 1, wx.EXPAND)

        field("parent", "父目录", length=4096)
        self.fields["parent"].SetHint("留空查全部，/ 表示根目录")
        grid.AddSpacer(1)
        self.fields["recursive"] = wx.CheckBox(self, label="包含下级目录中的记录")
        grid.Add(self.fields["recursive"])
        field("group", "分组", dict(all="全部记录", linked="已关联", unlinked="未关联"))
        field("kind", "类型", dict(all="文件和目录", file="文件", directory="目录"))
        field("name", "名称包含")
        field("exclude", "名称排除")
        field("extension", "扩展名")
        field("max_size", "最大大小 (B)", length=19)
        field("modified_from", "修改日期从", length=10)
        field("modified_to", "至（含当日）", length=10)
        field(
            "time_state",
            "修改时间",
            dict(
                all="全部时间",
                known="时间已知",
                unknown="时间未知",
                zoned="时间和时区已知",
                unzoned="时间已知，时区未知",
            ),
        )
        field(
            "sort",
            "排序",
            dict(
                scan="扫描顺序",
                path="路径",
                name="名称",
                extension="扩展名",
                size="大小",
                modified="修改时间",
                entry_offset="记录偏移",
            ),
        )
        grid.AddSpacer(1)
        self.fields["descending"] = wx.CheckBox(self, label="降序")
        grid.Add(self.fields["descending"])
        body.Add(grid, 0, wx.EXPAND)
        root.Add(body, 1, wx.EXPAND | wx.ALL, 14)
        hint = "日期和排序采用原记录时间，不换算时区。未知时间排在最后，日期范围会排除未知项。\n条件与主窗口的路径、最小大小、仅删除记录一起生效。同路径的记录可通过记录偏移区分。"
        root.Add(wx.StaticText(self, label=hint), 0, wx.LEFT | wx.RIGHT, 14)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        reset = wx.Button(self, label="重置组合条件")
        reset.Bind(wx.EVT_BUTTON, lambda e: self.restore(search.FileQuery()))
        buttons.Add(reset)
        buttons.AddStretchSpacer()
        ok = wx.Button(self, wx.ID_OK, "应用并查询")
        ok.SetDefault()
        ok.Bind(wx.EVT_BUTTON, self.apply)
        buttons.Add(ok, 0, wx.RIGHT, 8)
        buttons.Add(wx.Button(self, wx.ID_CANCEL, "取消"))
        root.Add(buttons, 0, wx.EXPAND | wx.ALL, 14)
        self.SetSizerAndFit(root)
        self.SetMinSize(self.Size)
        self.CentreOnParent()
        self.restore(frame.options)
        # Native tree controls select their first item on initial focus.
        self.fields["name"].SetFocus()
        t.Bind(wx.EVT_TREE_ITEM_EXPANDING, self.expand)
        t.Bind(wx.EVT_TREE_SEL_CHANGED, self.choose)
        t.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self.activate)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.destroyed)

    def destroyed(self, event):
        if event.GetEventObject() is self:
            self.stop.set()
        event.Skip()

    def restore(self, options):
        self.tree.UnselectAll()
        for key, ctrl in self.fields.items():
            value = getattr(options, key)
            if key in self.choices:
                ctrl.SetSelection(self.choices[key].index(value))
            elif key == "max_size":
                ctrl.SetValue("" if value is None else str(value))
            else:
                ctrl.SetValue(value)

    def apply(self, event=None):
        values = {
            key: self.choices[key][ctrl.GetSelection()]
            if key in self.choices
            else ctrl.GetValue()
            for key, ctrl in self.fields.items()
        }
        try:
            raw = values["max_size"].strip()
            if raw and not raw.isdecimal():
                raise ValueError("最大大小须为非负整数，留空表示不限")
            values["max_size"] = int(raw) if raw else None
            result = search.FileQuery(**values)
            minimum = self.frame.minimum.GetValue().strip()
            result.validate_size(int(minimum) if minimum.isdecimal() else 0)
        except ValueError as exc:
            wx.MessageBox(str(exc), "无法应用条件", parent=self)
            return
        self.result = result
        self.EndModal(wx.ID_OK)

    def choose(self, event):
        item = event.GetItem()
        if not item.IsOk():
            return
        data = self.tree.GetItemData(item)
        if isinstance(data, tuple):
            path, group = data
            self.fields["parent"].SetValue(path)
            self.fields["group"].SetSelection(self.choices["group"].index(group))
            if not path:
                self.fields["recursive"].SetValue(False)

    def activate(self, event):
        item = event.GetItem()
        skip = self.tree.GetItemData(item)
        if isinstance(skip, int):
            self.fetch(self.tree.GetItemParent(item), skip, item)
        else:
            self.choose(event)
            event.Skip()

    def expand(self, event):
        item = event.GetItem()
        if self.tree.GetChildrenCount(item, False) == 0:
            self.fetch(item, 0)
        event.Skip()

    def fetch(self, item, skip, more=None):
        key = item.GetID()
        if key in self.loading:
            return
        self.loading.add(key)
        path, group = self.tree.GetItemData(item)
        query = search.FileQuery(
            parent=path, group=group, kind="directory", sort="name"
        )
        self.status.SetLabel("正在查询目录索引…")
        task = self.frame.pool.submit(
            lambda: self.scan.page(
                self.disk,
                self.part,
                options=query,
                limit=self.PAGE_SIZE,
                skip=skip,
                cancel=self.stop,
            )
        )

        def finished():
            if self.stop.is_set() or not self:
                return
            self.loading.discard(key)
            try:
                page = task.result()
            except Exception as exc:
                self.status.SetLabel("加载失败，请收起后重试")
                wx.MessageBox(str(exc), "无法加载目录", parent=self)
                return
            t = self.tree
            if more:
                t.Delete(more)
            for row in page["files"]:
                label = row["name"] + ("  [删除]" if row["deleted"] else "")
                node = t.AppendItem(item, label, data=(row["path"], group))
                t.SetItemHasChildren(node)
            if page["next_skip"] is not None:
                t.AppendItem(item, "双击加载更多…", data=page["next_skip"])
            if not page["matched"]:
                t.SetItemHasChildren(item, False)
            self.status.SetLabel(f"此目录下有 {page['matched']:,} 个子目录")

        task.add_done_callback(
            lambda _: wx.CallAfter(finished) if not self.stop.is_set() else None
        )
