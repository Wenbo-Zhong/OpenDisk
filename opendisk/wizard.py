"""Read-only recovery workflows shared by the GUI, CLI and MCP."""

from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Literal

from . import catalog, discovery, export, image, preview, search

Scenario = Literal["deleted", "lost", "damaged"]
TITLES = {"deleted": "误删文件", "lost": "丢失分区", "damaged": "目录损坏"}
INTRO = {
    "deleted": "只列出有删除标记的文件。分配表显示空闲也不能证明原内容仍在。",
    "lost": "先指定搜索范围，再选择可浏览的候选卷。卷未确认，不修改分区表。",
    "damaged": "优先检查父目录无法关联的文件。只列可解析的记录，不修复目录或猜测原路径。",
}
LIMITS = dict(
    page=100,
    preview_bytes=4096,
    file_offset=preview.MAX_FILE_OFFSET,
    items=export.MAX_ITEMS,
    content_bytes=export.MAX_BYTES,
    search_bytes=discovery.MAX_BYTES,
)
NOTE = "只读核对普通文件的默认流。清单仅检查源，不检查目标或写入文件。预览或可读不证明恢复成功。"


@dataclass(frozen=True)
class Request:
    scenario: Scenario
    contains: str = ""
    all_files: bool = False
    skip: int = 0
    limit: int = 25
    preview_offset: int | None = None
    file_offset: int = 0
    length: int = 512
    entries: tuple[int, ...] = ()

    def __post_init__(self):
        if self.scenario not in TITLES:
            raise ValueError("请选择误删、丢失分区或目录损坏")
        if self.all_files and self.scenario != "damaged":
            raise ValueError("仅目录损坏场景可扩展到全部文件")
        if len(self.contains) > 256 or "\0" in self.contains:
            raise ValueError("路径关键字最多 256 字符，不能含空字符")
        if not 1 <= self.limit <= LIMITS["page"]:
            raise ValueError("向导每页 1–100 条")
        catalog.validate_page(self.skip, self.limit, 0)
        if self.preview_offset is None and (self.file_offset or self.length != 512):
            raise ValueError("指定文件内偏移或预览长度时须选择预览记录")
        if (
            not 0 <= self.file_offset <= preview.MAX_FILE_OFFSET
            or not 1 <= self.length <= 4096
        ):
            raise ValueError("文件内偏移须为 0–64 MiB，预览长度须为 1–4096 B")
        if len(self.entries) > export.MAX_ITEMS or len(set(self.entries)) != len(
            self.entries
        ):
            raise ValueError("清单最多 100 条，记录偏移不能重复")
        offsets = (
            (*self.entries, self.preview_offset)
            if self.preview_offset is not None
            else self.entries
        )
        if any(type(i) is not int or not 0 <= i < 2**63 for i in offsets):
            raise ValueError("记录偏移须为非负整数")

    def offsets(self):
        return set(self.entries) | (
            {self.preview_offset} if self.preview_offset is not None else set()
        )

    def check_search(self, part, start, end, max_bytes):
        if self != Request("lost") or part is not None:
            raise ValueError(
                "仅丢失分区可查找候选卷。请先指定范围，选卷后再筛选、预览或预检"
            )
        if start is None or end is None:
            raise ValueError("丢失分区须明确指定起点和排他终点（字节）")
        return discovery.MAX_BYTES if max_bytes is None else max_bytes


def _base(scenario):
    return dict(
        scenario=scenario,
        title=TITLES[scenario],
        read_only=True,
        limits=LIMITS.copy(),
        note=NOTE,
    )


def candidates(report):
    count = sum(row["can_browse"] for row in report["candidates"])
    actions = ["select_candidate"] if count else []
    if report["next_start"] is not None:
        actions.append("continue_search")
    if not actions:
        actions.append("change_range")
    advice = (
        "请选择可浏览候选卷，再核对目录。"
        if count
        else "本批没有可浏览候选卷。请查看命中依据和范围。"
    )
    return dict(
        **_base("lost"),
        stage="candidates",
        discovery=report,
        browsable=count,
        advice=advice,
        next_actions=actions,
    )


def _selected(scan, disk, part, request, options):
    # Reapply the exact same filters for off-page selections. Never trust path
    # strings, a client-supplied deleted flag or merely an in-range offset.
    offsets = sorted(request.offsets())
    if not offsets:
        return {}
    where, values, _ = options.sql(request.scenario == "deleted", request.contains, 0)
    marks = ",".join("?" for _ in offsets)
    with scan.lock, image.open_image(disk) as f:
        scan.verify(f, disk, part)
        rows = scan.db.execute(
            "SELECT name,entry_offset,deleted,size FROM files"
            + where
            + f" AND entry_offset IN ({marks})",
            (*values, *offsets),
        ).fetchall()
    if len(rows) != len(offsets):
        raise ValueError("所选记录不属于当前场景或筛选范围，请重新选择")
    return {r["entry_offset"]: r for r in rows}


def _preview(disk, part, request, row, cancel):
    try:
        data = preview.preview(
            disk,
            request.preview_offset,
            part,
            length=request.length,
            file_offset=request.file_offset,
            cancel=cancel,
        )
    except ValueError as exc:
        return dict(
            status="blocked", reason=str(exc), entry_offset=request.preview_offset
        )
    if (
        row["name"] != data["name"].rsplit("/", 1)[-1]
        or row["deleted"] != data["deleted"]
        or row["size"] != data["size"]
    ):
        raise ValueError("索引记录与镜像中的文件不一致，请重新扫描")
    return dict(status="read", **data)


def _focus(scan, disk, part, request, cancel):
    advice = INTRO[request.scenario]
    group = "all"
    if request.scenario == "damaged":
        if request.all_files:
            advice = "已扩展到全部可解析文件。未关联标记只表示原路径无法核实。"
        elif scan.info["filesystem"] != "NTFS":
            advice = (
                "此文件系统不能识别孤立的父引用。已列出全部可解析文件，不代表目录完整。"
            )
        else:
            # Determine scope before applying text or pagination so a miss never
            # silently widens an unlinked-only query.
            page = scan.page(
                disk,
                part,
                options=search.FileQuery(kind="file", group="unlinked"),
                limit=1,
                cancel=cancel,
            )
            if page["matched"]:
                group = "unlinked"
            else:
                advice = (
                    "未发现未关联文件。已列出全部可解析文件，不能据此排除目录损坏。"
                )
    return search.FileQuery(group=group, kind="file"), advice


def scan_directory(disk, part, *, cancel, progress):
    try:
        return catalog.scan(disk, part, cancel=cancel, progress=progress)
    except ValueError as exc:
        raise ValueError(
            f"目录无法读取。{exc}。请核对镜像或分区，必要时使用丢失分区查找。"
        ) from exc


def guide(disk, request, part=None, *, scan=None, cancel=None, progress=None):
    """Borrow an existing verified scan or dispose of a one-shot scan on every exit."""
    candidate = isinstance(disk, image.CandidateDisk)
    if not disk.path or disk.identity is None:
        raise ValueError("恢复向导仅接受普通镜像")
    if (request.scenario == "lost") != candidate:
        raise ValueError("丢失分区须先选择可浏览候选卷，其他场景使用原镜像或已有分区")
    if disk.parts and part is None:
        raise ValueError("请选择要检查的镜像分区，分区丢失时请改用丢失分区向导")
    catalog.checkpoint(cancel)
    context = (
        closing(scan_directory(disk, part, cancel=cancel, progress=progress))
        if scan is None
        else nullcontext(scan)
    )
    with context as current, image.open_image(disk):
        options, advice = _focus(current, disk, part, request, cancel)
        deleted = request.scenario == "deleted"
        listing = current.page(
            disk,
            part,
            options=options,
            contains=request.contains,
            deleted=deleted,
            skip=request.skip,
            limit=request.limit,
            details=True,
            cancel=cancel,
        )
        selected = _selected(current, disk, part, request, options)
        result = dict(
            **_base(request.scenario),
            stage="files",
            candidate=candidate,
            volume_offset=current.source["volume_offset"],
            volume_size=current.source["volume_size"],
            part=part,
            filters=dict(
                deleted_only=deleted,
                group=options.group,
                kind="file",
                contains=request.contains,
            ),
            listing=listing,
            preview=None,
            checklist=None,
            advice=advice,
        )
        actions = []
        if listing["files"]:
            actions.extend(["preview", "checklist"])
        elif not listing["matched"]:
            result["advice"] += (
                " 当前条件下未找到文件，可调整条件或在专业模式核对卷和目录。"
            )
        if listing["next_skip"] is not None:
            actions.append("next_page")
        if request.skip:
            actions.append("first_page")
        if options.group == "unlinked":
            actions.append("show_all")
        if request.preview_offset is not None:
            if progress:
                progress("核对预览记录", 1)
            result["stage"] = "preview"
            data = result["preview"] = _preview(
                disk, part, request, selected[request.preview_offset], cancel
            )
            if data.get("next_offset") is not None:
                actions.append("next_preview")
        if request.entries:

            def update(i, total):
                if progress:
                    progress(f"核对清单（共 {total} 项）", i)

            result["stage"] = "checklist"
            report = export.preflight(
                disk,
                list(request.entries),
                part,
                scan=current,
                cancel=cancel,
                progress=update,
            ).report
            result["checklist"] = report
            if report["counts"]["ready"]:
                actions.append("review_destination_locally")
        catalog.checkpoint(cancel)
        result["next_actions"] = [*actions, "professional"]
        return result
