"""Explicit, cancellable JPEG/PNG check for the selected record and stream."""

from base64 import b64decode
from io import BytesIO
from threading import Event
import wx

from .jobs import resources
from .picture import check_image, NOTE

LABELS = {"decoded": "解码通过", "decode_failed": "解码失败", "not_checked": "未检查"}


class PictureDialog(wx.Dialog):
    def __init__(self, panel, offset, stream_id):
        super().__init__(
            panel,
            title="图片检查与缩略图",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.stop = Event()
        self.result = None
        self.pending = True
        box = wx.BoxSizer(wx.VERTICAL)
        self.status = wx.StaticText(self, label="正在核对文件分布与分配状态…")
        self.status.SetFont(self.status.GetFont().Bold())
        box.Add(self.status, 0, wx.ALL, 14)
        body = wx.BoxSizer(wx.HORIZONTAL)
        holder = wx.Panel(self, size=(272, 272))
        holder.SetBackgroundColour("#E7ECF2")
        center = wx.BoxSizer(wx.VERTICAL)
        center.AddStretchSpacer()
        self.bitmap = wx.StaticBitmap(holder)
        center.Add(self.bitmap, 0, wx.ALIGN_CENTER_HORIZONTAL)
        self.placeholder = wx.StaticText(holder, label="暂无缩略图")
        center.Add(self.placeholder, 0, wx.ALIGN_CENTER_HORIZONTAL)
        center.AddStretchSpacer()
        holder.SetSizer(center)
        body.Add(holder, 0, wx.RIGHT, 14)
        stream = f"备用流 #{stream_id}" if stream_id else "默认流"
        self.details = wx.TextCtrl(
            self, size=(355, 272), style=wx.TE_READONLY | wx.TE_MULTILINE
        )
        self.header = f"记录偏移 {offset:,} B    {stream}\n"
        self.details.SetValue(
            self.header + "\n按内容识别 JPEG / PNG\n只在完整像素解码通过后显示缩略图。"
        )
        body.Add(self.details, 1, wx.EXPAND)
        box.Add(body, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 14)
        box.Add(
            wx.StaticText(
                self,
                label="输入 ≤ 4 MiB　像素 ≤ 1600 万　单边 ≤ 16384 px　缩略图 ≤ 256 × 256 px　解码 ≤ 8 秒",
            ),
            0,
            wx.ALL,
            14,
        )
        box.Add(wx.StaticText(self, label=NOTE), 0, wx.LEFT | wx.RIGHT, 14)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer()
        self.cancel_btn = wx.Button(self, label="取消检查")
        self.cancel_btn.Bind(wx.EVT_BUTTON, self.cancel)
        buttons.Add(self.cancel_btn, 0, wx.RIGHT, 8)
        buttons.Add(wx.Button(self, wx.ID_CANCEL, "关闭"))
        box.Add(buttons, 0, wx.EXPAND | wx.ALL, 14)
        self.SetSizerAndFit(box)
        self.SetMinSize(self.Size)
        self.CentreOnParent()
        self.Bind(wx.EVT_WINDOW_DESTROY, self.destroyed)
        disk, part, scan = panel.disk, panel.part, panel.frame.directory_index
        task = panel.frame.pool.submit(
            lambda: check_image(
                disk,
                offset,
                part,
                scan=scan,
                stream_id=stream_id,
                thumbnail=True,
                cancel=self.stop,
            ),
            resources(disk, panel.frame.disks),
        )
        task.add_done_callback(
            lambda t: wx.CallAfter(self.finished, t) if self else None
        )

    def destroyed(self, event):
        if event.GetEventObject() is self:
            self.stop.set()
        event.Skip()

    def cancel(self, event=None):
        self.stop.set()
        self.status.SetLabel("正在取消…")
        self.cancel_btn.Disable()

    def finished(self, task):
        if not self:
            return
        self.pending = False
        self.cancel_btn.Disable()
        try:
            result = task.result()
        except Exception as exc:
            self.status.SetLabel("未检查")
            self.details.SetValue(self.header + "\n" + str(exc))
            return
        if self.stop.is_set():
            result = dict(
                result,
                status="not_checked",
                reason="cancelled",
                message="已取消图片检查",
                thumbnail=None,
            )
        self.result = result
        status = result["status"]
        self.status.SetLabel(
            LABELS[status] + "  ·  " + (result["format"] or "格式未知")
        )
        self.status.SetForegroundColour(
            {
                "decoded": "#166442",
                "decode_failed": "#A42B22",
                "not_checked": "#80520A",
            }[status]
        )
        lines = [self.header, result["message"]]
        if result["extension_matches"] is False:
            lines.append("扩展名与内容签名不符")
        if result["width"]:
            lines.append(f"原始尺寸  {result['width']} × {result['height']} px")
        if result["size"] is not None:
            lines.append(f"已读  {result['bytes_read']:,} / {result['size']:,} B")
        if result["deleted"]:
            lines.append("\n删除候选，可能已被覆盖")
        if result["allocation"]:
            lines.append(result["allocation"]["reason"])
        thumb = result["thumbnail"]
        if thumb:
            img = wx.Image(BytesIO(b64decode(thumb["base64"])), type=wx.BITMAP_TYPE_PNG)
            self.bitmap.SetBitmap(wx.Bitmap(img))
            self.placeholder.Hide()
            self.bitmap.Parent.Layout()
            lines.append(f"缩略图  {thumb['width']} × {thumb['height']} px")
        self.details.SetValue("\n".join(lines))
        self.Layout()
