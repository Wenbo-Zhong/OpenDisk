import argparse
import json
import sys
from dataclasses import asdict, fields
from subprocess import TimeoutExpired

from . import backend, image, search, wizard, deep, compare

REPAIR_COMMANDS = ("repair-gpt", "repair-virtual-gpt")
RECOVERY_COMMANDS = ("recover-batch", "recover-operation")


def _image_progress(enabled):
    last = -1

    def update(done, total):
        nonlocal last
        percent = done * 100 // max(1, total)
        if last != percent:
            print(f"核对镜像 {percent}%  ({done}/{total} B)", file=sys.stderr)
            last = percent

    return update if enabled else None


def _edit_gpt(args):
    import signal
    from . import export_target as target, gpt_edit

    def unique(pairs):
        row = dict(pairs)
        if len(row) != len(pairs):
            raise ValueError("操作含重复参数")
        return row

    if len(args.operation) > gpt_edit.MAX_OPERATIONS or any(
        len(s) > 2048 for s in args.operation
    ):
        raise ValueError("每批最多 32 项，每项 JSON 最多 2048 字符")
    try:
        ops = [json.loads(s, object_pairs_hook=unique) for s in args.operation]
    except (RecursionError, json.JSONDecodeError):
        raise ValueError("每项操作须为单个 JSON 对象") from None
    with target.pinned_image(args.path) as path, target.locked_file(path, "rb"):
        disk = image.raw_source(path, args.sector)
    if args.confirm is None:
        plan = gpt_edit.begin(disk, local=True).plan(ops)
        result = plan.report(args.skip, args.limit)
        if plan.changed:
            result.update(
                confirmation=plan.confirmation(disk), backup_path=str(plan.backup_path(disk))
            )
        return result
    if args.skip or args.limit != 50:
        raise ValueError("分页参数只用于预览，请在保存时省略")
    previous = signal.getsignal(signal.SIGINT)
    try:
        return gpt_edit.save(
            disk, ops, args.confirm, progress=_image_progress(args.progress),
            committing=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
        )
    finally:
        signal.signal(signal.SIGINT, previous)


def _local_action(args):
    """All local image changes default to preview. Never infer a blank disk's sector size."""
    import signal
    from . import export_target as target

    if args.command == "undo-gpt":
        from . import gpt_undo as action
        params = (args.snapshot, args.proof)
    elif args.command == "undo-batch":
        from . import gpt_batch_undo as action
        if args.confirm is not None and not args.proof:
            raise ValueError("撤销含格式化的批次需要保存时独立保留的 --proof 和预览返回的 --confirm")
        params = (args.snapshot, args.proof)
    elif args.command == "recover-batch":
        from . import gpt_recovery as action
        params = (args.snapshot,)
    elif args.command == "recover-operation":
        from . import single_recovery as action
        params = (args.snapshot,)
    elif args.command == "init-gpt":
        from . import gpt_init as action
        params = ()
    else:
        from . import fat_format as action
        params = (args.slot, args.partition_guid, args.label)
    with target.pinned_image(args.path) as path, target.locked_file(path, "rb"):
        disk = image.raw_source(path, args.sector)
    progress = _image_progress(args.progress)
    if args.confirm is None:
        return action.preflight(disk, *params, progress=progress)
    previous = signal.getsignal(signal.SIGINT)
    try:
        return action.execute(
            disk, *params, args.confirm, progress=progress,
            committing=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
        )
    finally:
        signal.signal(signal.SIGINT, previous)


def _snapshot(args):
    import signal
    from . import export_target as target, gpt_snapshot

    with target.pinned_image(args.path) as path, target.locked_file(path, "rb"):
        disk = image.raw_source(path, args.sector)

    def update(done, total):
        nonlocal percent
        value = done * 100 // total
        if args.progress and value != percent:
            percent = value
            print(f"核对分区表外的内容 {percent}%  ({done}/{total} B)", file=sys.stderr)

    percent = -1
    if args.command == "backup-gpt":
        return gpt_snapshot.backup(disk, args.save, progress=update)
    if args.confirm is None:
        return gpt_snapshot.preflight(
            disk, args.snapshot, expected_sha256=args.sha256, progress=update
        )
    previous = signal.getsignal(signal.SIGINT)
    try:
        return gpt_snapshot.execute(
            disk, args.snapshot, args.confirm, expected_sha256=args.sha256, progress=update,
            committing=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
        )
    finally:
        signal.signal(signal.SIGINT, previous)


def _repair_gpt(args):
    import signal

    if args.command == "repair-virtual-gpt":
        from . import virtual_gpt

        if args.confirm is None:
            return virtual_gpt.preflight(args.path)
        execute, source = virtual_gpt.execute, args.path
    else:
        from . import gpt_repair

        source = gpt_repair.inspect_local(args.path, args.sector)
        if args.confirm is None:
            return gpt_repair.preflight(source, local=True)
        execute = gpt_repair.execute
    # Do not let Ctrl+C interrupt writes, read-back or rollback.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return execute(source, args.confirm)
    finally:
        signal.signal(signal.SIGINT, previous)


def _source(args):
    from .discovery import find_volumes, MAX_BYTES

    disk = image.inspect(args.path, args.sector)
    find = args.command == "find-volumes"
    if not find and args.candidate_offset is None:
        if (
            args.start is not None
            or args.end is not None
            or args.max_bytes is not None
            or (args.progress and args.command != "export")
        ):
            raise ValueError("搜索范围须配合 --candidate-offset 使用")
        return disk
    if args.start is None or args.end is None:
        raise ValueError("候选卷需要显式 --start 和 --end 字节范围")
    if not find and (
        args.part is not None
        or getattr(args, "load_index", None) is not None
        or getattr(args, "save_index", None) is not None
    ):
        raise ValueError("候选卷不能与分区序号或持久索引一起使用")
    last = -1

    def progress(done, total):
        nonlocal last
        if done == 0 or done == total or done - last >= 1 << 20:
            print(f"扫描已读 {done}/{total} B", file=sys.stderr, flush=True)
            last = done

    batch = find_volumes(
        disk,
        args.start,
        args.end,
        max_bytes=MAX_BYTES if args.max_bytes is None else args.max_bytes,
        progress=progress if args.progress else None,
    )
    return batch.report if find else batch.volume(args.candidate_offset)


def _wizard(args):
    from contextlib import closing, nullcontext
    from . import discovery, index_file

    request = wizard.Request(
        args.scenario,
        contains=args.contains,
        all_files=args.all_files,
        skip=args.skip,
        limit=args.limit,
        preview_offset=args.preview,
        file_offset=args.file_offset,
        length=args.length,
        entries=tuple(args.entries or ()),
    )
    disk = image.inspect(args.path, args.sector)

    def update(label, count):
        if args.progress:
            print(f"{label}  {count}", file=sys.stderr, flush=True)

    if args.scenario == "lost":
        if args.load_index is not None:
            raise ValueError("候选卷不支持持久索引")
        choose = args.candidate_offset is not None
        search = wizard.Request("lost") if choose else request
        budget = search.check_search(args.part, args.start, args.end, args.max_bytes)
        batch = discovery.find_volumes(
            disk,
            args.start,
            args.end,
            max_bytes=budget,
            progress=lambda n, total: update(f"查找候选卷（预算 {total} B）", n),
        )
        if not choose:
            return wizard.candidates(batch.report)
        disk = batch.volume(args.candidate_offset)
    elif any(
        v is not None
        for v in (args.candidate_offset, args.start, args.end, args.max_bytes)
    ):
        raise ValueError("搜索范围和候选卷仅用于丢失分区场景")
    with (
        closing(index_file.load(disk, args.part, args.load_index, progress=update))
        if args.load_index is not None
        else nullcontext()
    ) as scan:
        return wizard.guide(disk, request, args.part, scan=scan, progress=update)


def _deep(args):
    import signal
    from threading import Event
    from . import export

    if (args.confirm is not None or args.destination is not None) and not args.entries:
        raise ValueError("另存前须用 --entries 选择本批候选起点")
    if args.confirm is not None and not args.destination:
        raise ValueError("执行另存须指定目标目录并提供预检确认码")
    disk = deep.source(args.path, args.sector)
    stop = Event()

    def progress(done, total):
        if args.progress:
            print(f"扫描已读 {done}/{total} B", file=sys.stderr, flush=True)

    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        batch = deep.scan(
            disk,
            args.start,
            args.end,
            max_bytes=args.max_bytes,
            limit=args.limit,
            checkpoint=args.checkpoint,
            cancel=stop,
            progress=progress,
        )
        result = batch.report
        if args.entries and not result["cancelled"]:
            plan = export.preflight(
                disk,
                args.entries,
                destination=args.destination,
                carved=batch,
                cancel=stop,
            )
            review = plan.report
            if args.confirm is not None and not review["cancelled"]:
                review = export.execute(plan, args.confirm, cancel=stop)
            result["export"] = review
        return result
    finally:
        signal.signal(signal.SIGINT, previous)


def main():
    parser = argparse.ArgumentParser(prog="opendisk")
    cmd = parser.add_subparsers(dest="command")
    cmd.add_parser("list")
    smart = cmd.add_parser("smart", help="SMART 健康报告或内置组件自检")
    mode = smart.add_mutually_exclusive_group(required=True)
    mode.add_argument("number", nargs="?", type=int, help="物理盘号")
    mode.add_argument(
        "--version", action="store_true", help="仅验证内置 smartctl，不访问设备"
    )
    show = cmd.add_parser("image")
    show.add_argument("path")
    show.add_argument("--sector", type=int, choices=(512, 4096))
    show.add_argument("--lba", type=int)
    edit = cmd.add_parser(
        "edit-gpt", allow_abbrev=False, help="预览 GPT 新建、删除和 FAT32 快速格式化队列，确认后保存",
        description=(
            "在本机普通 RAW 镜像上预览整批操作。省略操作可查看原始 GPT 槽号和可用空间。"
            "快速格式化会导致原文件无法按原目录访问，不会擦除其余数据簇。"
            "含格式化的批次保存前生成一份 .odbak 备份。请单独保管保存后返回的 undo_proof，"
            "可用 undo-batch 检查是否仍能安全撤销。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "在可用空间新建 40 MiB 分区并预览快速格式化时，可依次给两项 --operation 传入以下 JSON\n"
            '  {"action":"create","start":1048576,"length":41943040}\n'
            '  {"action":"format","create_index":1,"label":"DATA"}'
        ),
    )
    edit.add_argument("path", help="健康的标准 GPT 整盘 RAW 镜像")
    edit.add_argument("--sector", type=int, choices=(512, 4096), default=512,
                      help="逻辑扇区大小，默认 512 B")
    edit.add_argument(
        "--operation", action="append", default=[], metavar="JSON",
        help=(
            "每项一个 JSON 对象，最多 32 项。create 使用 start、length（字节），"
            "delete 使用 slot 和 partition_guid。format 对已有分区使用 slot 和 partition_guid，"
            "对本批新分区可使用 create_index（前面 create 在整批操作中的序号，从 1 开始）。"
            "可选 label 最多 11 个 ASCII 字母、数字、内部空格、下划线或连字符，默认空卷标。"
        ),
    )
    edit.add_argument("--skip", type=int, default=0, help="预览跳过的区域数")
    edit.add_argument("--limit", type=int, default=50, help="每页预览区域数，最多 100")
    edit.add_argument("--progress", action="store_true", help="保存时向标准错误输出核对进度")
    edit.add_argument("--confirm", help="同一镜像与整批操作的预览 confirmation，显式保存更改")
    undo = cmd.add_parser("undo-gpt", allow_abbrev=False, help="撤销一次已保存的 GPT 分区创建或删除")
    batch = cmd.add_parser(
        "undo-batch", allow_abbrev=False, help="核验 .odbak 统一备份，预览或撤销含 FAT32 格式化的批次",
        description=(
            "核验原镜像上的 .odbak 统一备份，列出待恢复的分区及覆盖范围。"
            "新版备份将核对整份镜像，发现后续写入会阻止撤销。旧版备份或缺少独立凭据时仅可预览。"
            "请先保留完整副本，使用 --proof 核对预览后再添加 --confirm 以撤销整批。"
        ),
    )
    recovery = cmd.add_parser(
        "recover-batch", allow_abbrev=False, help="诊断 GPT 与 FAT32 批量写入中断，预览恢复范围",
        description=(
            "使用同一份原始 RAW 镜像、保存前的 .odbak 统一备份和本机中断日志，"
            "核对 GPT 与各卷写入状态。仅 status=ready 时可用 --confirm 另行确认，"
            "将整批恢复到最初保存前的状态。请先保留完整副本。"
            "非 512 B 扇区的镜像请指定 --sector 4096。"
        ),
    )
    operation = cmd.add_parser(
        "recover-operation", allow_abbrev=False,
        help="诊断纯 GPT 编辑、空盘初始化或独立 FAT32 格式化中断，预览恢复范围",
        description=(
            "使用同一份普通 RAW 镜像、操作前备份和本机日志核对中断状态。"
            "先保留完整副本。默认只诊断，核对待恢复区域后，仅 status=ready 可另行用 "
            "--confirm 确认恢复至该操作前。初始化恢复会还原全零镜像。"
            "4096 B 扇区请指定 --sector 4096。统一备份 .odbak 请用 recover-batch。"
        ),
    )
    init = cmd.add_parser("init-gpt", allow_abbrev=False, help="仅对全零的普通 RAW 镜像初始化空 GPT")
    fmt = cmd.add_parser("format-fat32", allow_abbrev=False, help="快速格式化指定 GPT 分区，会导致原文件无法访问")
    for action in (undo, batch, recovery, operation, init, fmt):
        action.add_argument("path", help="本机普通 RAW 整盘镜像")
        action.add_argument("--sector", type=int, choices=(512, 4096), default=512,
                            required=action is init, help="逻辑扇区字节数，初始化时必填，其他默认 512")
        action.add_argument("--progress", action="store_true", help="向标准错误输出核对进度")
        action.add_argument("--confirm", help="默认只预览。提供相同参数的预览 confirmation 后写入")
    undo.add_argument("snapshot", help="编辑时生成的 .gpt-edit-*.odgpt 保存前快照")
    undo.add_argument("--proof", required=True, help="成功保存编辑时独立保留的 undo_proof")
    for action in (batch, recovery):
        action.add_argument("snapshot", help="同一镜像在 edit-gpt 保存前生成的 .batch-*.odbak 统一备份")
    operation.add_argument(
        "snapshot", help="请保留原文件名。选择 .gpt-edit-*.odgpt、.gpt-init-*.bak 或 .fat32-*.bak 操作前备份",
    )
    batch.add_argument("--proof", default="", help="成功保存批次时独立保留的 64 位十六进制 undo_proof")
    fmt.add_argument("--slot", type=int, required=True, help="edit-gpt 中的原始 GPT 槽号，从 1 开始")
    fmt.add_argument("--partition-guid", required=True, help="所选分区的唯一 GUID")
    fmt.add_argument("--label", default="", help="可选 FAT32 卷标，最多 11 个字符")
    snap = cmd.add_parser(
        "backup-gpt", allow_abbrev=False, help="核对健康双表，可新建 .odgpt 快照"
    )
    restore = cmd.add_parser(
        "restore-gpt", allow_abbrev=False, help="核对原镜像与 GPT 快照，本机确认后还原"
    )
    for action in (snap, restore):
        action.add_argument("path", help="本机普通 RAW 整盘镜像")
        action.add_argument("--sector", type=int, choices=(512, 4096), default=512,
                            help="逻辑扇区大小，默认 512 B。不根据损坏的表头推断")
        action.add_argument("--progress", action="store_true", help="将内容核对进度写至 stderr")
    snap.add_argument("--save", help="新建指定 .odgpt 文件，不覆盖。省略时只检查双表")
    restore.add_argument("snapshot", help="同一镜像的可信 .odgpt 快照")
    restore.add_argument("--sha256", help="备份时另行保存的快照摘要，无完整副本时必须提供")
    restore.add_argument("--confirm", help="确认上次只读预检的 confirmation，备份当前状态后写回")
    repair = cmd.add_parser(
        "repair-gpt",
        allow_abbrev=False,
        help="预检普通镜像的 GPT 单侧修复，确认后备份并写回",
        description=(
            "默认只读。仅在 GPT 主表、备份表恰有一侧可用时考虑修复。"
            "请核对镜像、修复方向和字节范围，再使用同一组参数及确认码执行。"
        ),
    )
    repair.add_argument("path", help="整盘 RAW 镜像文件，VHD/VHDX 请使用 repair-virtual-gpt")
    repair.add_argument(
        "--sector", type=int, choices=(512, 4096), help="逻辑扇区大小 (B)，默认自动识别"
    )
    virtual = cmd.add_parser(
        "repair-virtual-gpt",
        allow_abbrev=False,
        help="预检已附加且脱机的本地 VHD/VHDX 虚拟盘，确认后备份并写回 GPT",
        description=(
            "默认只读。需管理员权限，不会自动提权、附加虚拟盘或更改联机状态。"
            "请核对虚拟盘文件、设备号、修复方向和字节范围，再用同一路径及确认码执行。"
        ),
    )
    virtual.add_argument("path", help="已附加且脱机的本地 VHD/VHDX 文件，不接受设备号或设备路径")
    for action in (repair, virtual):
        action.add_argument(
            "--confirm",
            metavar="TOKEN",
            help="使用上次预检的 confirmation，在原文件旁新建备份并写回 GPT",
        )
    find = cmd.add_parser("search", help="在普通镜像中查找十六进制字节序列")
    find.add_argument("path")
    find.add_argument("hex")
    find.add_argument("--start", type=int, default=0, help="起始字节偏移")
    find.add_argument("--sector", type=int, choices=(512, 4096))
    diff = cmd.add_parser(
        "compare", allow_abbrev=False, help="只读比较两份 RAW 镜像的指定字节范围",
        description="选择预设范围，或同时给出 --start 和 --length。只统计相同相对位置的字节差异。",
    )
    diff.add_argument("left", help="左侧普通镜像")
    diff.add_argument("right", help="右侧普通镜像")
    diff.add_argument("--sector", type=int, choices=(512, 4096), default=512,
                      help="两侧逻辑扇区大小，默认 512 B。为限制读取范围，不自动探测")
    diff.add_argument("--region", choices=("custom", "mbr", "primary", "backup"), default="custom",
                      help="自定义、首 512 B、标准 GPT 主表或备份表固定范围")
    diff.add_argument("--start", type=int, help="左侧起点，字节")
    diff.add_argument("--right-start", type=int, help="右侧起点，字节。省略时同左侧")
    diff.add_argument("--length", type=int, help=f"每侧比较长度，1 至 {compare.MAX_BYTES} 字节")
    diff.add_argument("--skip", type=int, default=0, help="跳过的差异段数")
    diff.add_argument("--limit", type=int, default=50, help=f"每页差异段数，最多 {compare.PAGE}")
    files = cmd.add_parser(
        "files", help="只读列出 NTFS / exFAT / FAT16 / FAT32 目录记录"
    )
    files.add_argument("path")
    files.add_argument("--sector", type=int, choices=(512, 4096))
    files.add_argument(
        "--part", type=int, help="按起始地址排序，从 1 开始，省略则从镜像头读取卷"
    )
    files.add_argument("--deleted", action="store_true")
    files.add_argument("--contains", default="")
    files.add_argument("--min-size", type=int, default=0)
    files.add_argument(
        "--details",
        action="store_true",
        help="显示名称、父目录、未关联标志、修改时间、来源及 UTC 偏移分钟，未知为 null",
    )
    files.add_argument("--parent", default="", help="精确父目录路径，例如 / 或 /文档")
    files.add_argument("--recursive", action="store_true", help="包括指定目录的后代")
    files.add_argument(
        "--group",
        choices=("all", "linked", "unlinked"),
        default="all",
        help="全部、已关联或未关联",
    )
    files.add_argument(
        "--kind",
        choices=("all", "file", "directory"),
        default="all",
        help="配合 --parent 逐级浏览",
    )
    files.add_argument("--name", default="", help="文件或目录名包含的字面片段")
    files.add_argument("--exclude", default="", help="排除名称含该片段的记录")
    files.add_argument("--extension", default="", help="最后一级扩展名，可带点")
    files.add_argument("--max-size", type=int, help="大小上限，含端点，单位 B")
    files.add_argument(
        "--modified-from", default="", help="按原记录日期，含起始日 YYYY-MM-DD"
    )
    files.add_argument(
        "--modified-to", default="", help="含结束日 YYYY-MM-DD，未知日期不匹配"
    )
    files.add_argument(
        "--time-state",
        default="all",
        choices=("all", "known", "unknown", "zoned", "unzoned"),
        help="全部、时间已知、时间未知、有时区、时间已知但无时区",
    )
    files.add_argument(
        "--sort",
        choices=search.SORT_KEYS,
        default="scan",
        help="按记录原值排序，同值保持扫描顺序，未知时间始终在后",
    )
    files.add_argument("--descending", action="store_true")
    files.add_argument("--limit", type=int, default=500)
    files.add_argument("--skip", type=int, default=0, help="跳过的匹配条数")
    indexes = files.add_mutually_exclusive_group()
    indexes.add_argument(
        "--save-index",
        metavar="INDEX",
        help="保存未筛选的完整目录索引到新文件，校验整个镜像",
    )
    indexes.add_argument(
        "--load-index",
        metavar="INDEX",
        help="校验镜像后加载已保存的目录索引，无需重新扫描",
    )
    streams = cmd.add_parser("streams", help="分页列出 NTFS 普通文件的备用数据流")
    streams.add_argument("path")
    streams.add_argument("entry_offset", type=int, help="files 返回的记录字节偏移")
    streams.add_argument("--part", type=int)
    streams.add_argument("--sector", type=int, choices=(512, 4096))
    streams.add_argument("--skip", type=int, default=0, help="跳过的流数，默认 0")
    streams.add_argument("--limit", type=int, default=25, help="每页 1–100 条")
    peek = cmd.add_parser("preview", help="按记录偏移分页预览文件或备用数据流")
    peek.add_argument("path")
    peek.add_argument(
        "entry_offset", type=int, help="files 返回的 entry_offset，十进制字节"
    )
    peek.add_argument("--part", type=int)
    peek.add_argument("--sector", type=int, choices=(512, 4096))
    peek.add_argument("--length", type=int, default=512, help="预览字节数，最多 4096")
    peek.add_argument(
        "--file-offset", type=int, default=0, help="文件内字节偏移，最多 64 MiB"
    )
    check = cmd.add_parser("allocation", help="检查已删除文件的数据簇占用情况")
    check.add_argument("path")
    check.add_argument("entry_offset", type=int)
    check.add_argument("--part", type=int)
    check.add_argument("--sector", type=int, choices=(512, 4096))
    extents = cmd.add_parser("extents", help="查看文件分布、分配证据和扇区位置")
    extents.add_argument("path")
    extents.add_argument("entry_offset", type=int, help="files 返回的记录字节偏移")
    extents.add_argument("--part", type=int)
    extents.add_argument("--sector", type=int, choices=(512, 4096))
    extents.add_argument(
        "--file-offset", type=int, help="定位所选流内的字节，并从对应段开始列出"
    )
    extents.add_argument("--limit", type=int, default=25, help="每页 1–100 段")
    extents.add_argument("--skip", type=int, default=0, help="跳过的段数")
    extents.add_argument("--load-index", metavar="INDEX", help="加载并校验已有目录索引")
    picture = cmd.add_parser(
        "check-image", help="按内容检查单幅 JPEG/PNG，解码预算 4 MiB、1600 万像素、8 秒"
    )
    picture.add_argument("path")
    picture.add_argument("entry_offset", type=int, help="files 返回的记录字节偏移")
    picture.add_argument("--part", type=int)
    picture.add_argument("--sector", type=int, choices=(512, 4096))
    picture.add_argument(
        "--load-index", metavar="INDEX", help="复核已有目录索引和所选记录"
    )
    picture.add_argument(
        "--thumbnail",
        action="store_true",
        help="解码通过时返回最长边 256 像素的 PNG（Base64）",
    )
    export_cmd = cmd.add_parser(
        "export", help="所选普通文件另存。默认仅预检，复核清单后用 --confirm 确认"
    )
    export_cmd.add_argument("path")
    export_cmd.add_argument(
        "entries", type=int, nargs="+", help="1–100 个文件记录偏移 (B)，默认流"
    )
    export_cmd.add_argument("--sector", type=int, choices=(512, 4096))
    export_cmd.add_argument("--part", type=int)
    export_cmd.add_argument("--load-index", metavar="INDEX")
    export_cmd.add_argument(
        "--destination", help="独立、已存在的本地目录，省略则仅检查源"
    )
    export_cmd.add_argument(
        "--confirm",
        metavar="TOKEN",
        help="复用同一组参数并传入上次目标预检的 confirmation",
    )
    lost = cmd.add_parser(
        "find-volumes", help="在显式字节范围内只读查找候选卷，不修改分区表"
    )
    lost.add_argument("path")
    lost.add_argument("--sector", type=int, choices=(512, 4096))
    guide = cmd.add_parser(
        "wizard",
        help="恢复向导 · 只读预览和清单",
        description="deleted 误删文件，lost 丢失分区，damaged 目录损坏。先列记录，再用记录偏移预览和预检。保留 files、preview、extents、export 等专业命令。",
        epilog="lost 先指定 --start 和 --end，选卷后重复范围并加 --candidate-offset。--preview 和 --entries 使用 listing.files 中的 entry_offset（字节）。清单不写入，目标核对及确认另用 export。",
    )
    guide.add_argument("scenario", choices=tuple(wizard.TITLES))
    guide.add_argument("path", help="普通 RAW 镜像")
    guide.add_argument("--part", type=int, help="已有分区序号，从 1 开始")
    guide.add_argument("--sector", type=int, choices=(512, 4096))
    guide.add_argument("--load-index", help="复核并使用已有 .odix，不适用于候选卷")
    guide.add_argument("--contains", default="", help="路径包含的文字，最多 256 字符")
    guide.add_argument(
        "--all-files", action="store_true", help="目录损坏时扩展到全部可解析文件"
    )
    guide.add_argument("--limit", type=int, default=25, help="每页 1–100 个文件")
    guide.add_argument(
        "--skip", type=int, default=0, help="使用 listing.next_skip 翻页"
    )
    guide.add_argument(
        "--preview", type=int, help="预览一条记录的默认流，参数为记录偏移 B"
    )
    guide.add_argument(
        "--file-offset", type=int, default=0, help="文件内偏移 B，最大 64 MiB"
    )
    guide.add_argument("--length", type=int, default=512, help="预览长度 1–4096 B")
    guide.add_argument(
        "--entries",
        nargs="+",
        type=int,
        help="清单中 1–100 个记录偏移 B，源预检最多 64 MiB",
    )
    for action in (
        lost,
        files,
        peek,
        streams,
        check,
        extents,
        picture,
        export_cmd,
        guide,
    ):
        if action is not lost:
            action.add_argument(
                "--candidate-offset",
                type=int,
                help="按原搜索范围复核并浏览指定候选卷起点，单位 B",
            )
        action.add_argument(
            "--start",
            type=int,
            required=action is lost,
            help="候选卷扫描起点 B，须按逻辑扇区对齐",
        )
        action.add_argument(
            "--end", type=int, required=action is lost, help="搜索与候选卷的排他终点 B"
        )
        action.add_argument(
            "--max-bytes", type=int, help="含探测在内的实际读取预算，默认及上限 64 MiB"
        )
        action.add_argument(
            "--progress", action="store_true", help="进度写入 stderr，Ctrl+C 取消"
        )
    for action in (peek, check, extents, picture):
        action.add_argument(
            "--stream-id",
            type=int,
            help="同一记录的 streams 返回的备用流 ID，省略则用默认数据流",
        )
    carve = cmd.add_parser(
        "deep-scan",
        help="按连续 JPEG、PNG 特征深度扫描，可用检查点继续",
        description="仅普通镜像，含起点、不含终点。下一批沿用相同范围并传入 checkpoint。默认仅读。另存时重放所选批次的原始参数，不能用下一批的检查点。",
    )
    carve.add_argument("path")
    carve.add_argument("--start", type=int, required=True, help="起始字节偏移")
    carve.add_argument("--end", type=int, required=True, help="排他终点 B")
    carve.add_argument(
        "--sector",
        type=int,
        choices=(512, 4096),
        default=512,
        help="检查点绑定的扇区大小，默认 512 B。与其他入口续扫时须一致",
    )
    carve.add_argument(
        "--max-bytes",
        type=int,
        default=deep.DEFAULT_BYTES,
        help="本批读取预算 512 B–64 MiB，默认 8 MiB",
    )
    carve.add_argument(
        "--limit", type=int, default=25, help="每批最多 1–100 个签名，最多解码 4 次"
    )
    carve.add_argument("--checkpoint", help="上一批返回的检查点文本，非文件路径")
    carve.add_argument(
        "--progress",
        action="store_true",
        help="进度写入 stderr，Ctrl+C 请求停止并返回检查点",
    )
    carve.add_argument(
        "--entries", type=int, nargs="+", help="本批候选起点 B，另存前先预检"
    )
    carve.add_argument("--destination", help="预检已存在的独立本地目录")
    carve.add_argument(
        "--confirm", help="显式确认上次目标预检返回的 export.confirmation"
    )
    cmd.add_parser("testdisk").add_argument("path")
    photo = cmd.add_parser("photorec")
    photo.add_argument("path")
    photo.add_argument("destination")
    args = parser.parse_args()
    if args.command == "list":
        disks, warning = backend.inventory()
        result = {"devices": [asdict(d) for d in disks], "warning": warning}
    elif args.command == "smart":
        result = backend.smartctl_info() if args.version else backend.smart(args.number)
    elif args.command == "image":
        disk = image.inspect(args.path, args.sector)
        if args.lba is not None:
            print(image.page(disk, args.lba))
            return
        result = asdict(disk)
        result.pop("identity", None)
    elif args.command == "edit-gpt":
        result = _edit_gpt(args)
    elif args.command in ("undo-gpt", "undo-batch", *RECOVERY_COMMANDS, "init-gpt", "format-fat32"):
        result = _local_action(args)
    elif args.command in ("backup-gpt", "restore-gpt"):
        result = _snapshot(args)
    elif args.command in REPAIR_COMMANDS:
        result = _repair_gpt(args)
    elif args.command == "compare":
        result = compare.compare_images(
            image.raw_source(args.left, args.sector), image.raw_source(args.right, args.sector),
            region=args.region, start=args.start, length=args.length,
            right_start=args.right_start, skip=args.skip, limit=args.limit,
        )
    elif args.command == "search":
        disk = image.inspect(args.path, args.sector)
        offset = image.search(disk, bytes.fromhex(args.hex), args.start)
        result = {"found": offset is not None, "offset": offset}
        if offset is not None:
            result["lba"], result["within_sector"] = divmod(offset, disk.sector)
    elif args.command == "find-volumes":
        result = _source(args)
    elif args.command == "wizard":
        result = _wizard(args)
    elif args.command == "deep-scan":
        result = _deep(args)
    elif args.command == "export":
        from contextlib import closing, nullcontext
        from threading import Event
        import signal
        from . import export, index_file

        if args.confirm is not None and not args.destination:
            raise ValueError("执行导出须指定独立目标目录及预检确认码")
        disk = _source(args)
        stop = Event()

        def update(i, n):
            if args.progress:
                print(f"已处理 {i}/{n} 项", file=sys.stderr, flush=True)

        with (
            closing(index_file.load(disk, args.part, args.load_index))
            if args.load_index is not None
            else nullcontext()
        ) as scan:
            # Turn Ctrl+C into cooperative cancellation, including during atomic publication.
            previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
            try:
                plan = export.preflight(
                    disk,
                    args.entries,
                    args.part,
                    destination=args.destination,
                    scan=scan,
                    cancel=stop,
                    progress=update,
                )
                result = plan.report
                if args.confirm is not None and not result["cancelled"]:
                    result = export.execute(
                        plan, args.confirm, cancel=stop, progress=update
                    )
            finally:
                signal.signal(signal.SIGINT, previous)
    elif args.command == "files":
        from contextlib import closing
        from . import catalog, index_file

        disk = _source(args)
        catalog.validate_page(args.skip, args.limit, args.min_size)
        options = search.FileQuery(
            **{f.name: getattr(args, f.name) for f in fields(search.FileQuery)}
        )
        options.validate_size(args.min_size)
        with closing(
            index_file.load(disk, args.part, args.load_index)
            if args.load_index is not None
            else catalog.scan(disk, args.part)
        ) as scan:
            result = scan.page(
                disk,
                args.part,
                deleted=args.deleted,
                contains=args.contains,
                minimum=args.min_size,
                options=options,
                details=args.details,
                limit=args.limit,
                skip=args.skip,
            )
            if args.save_index is not None or args.load_index is not None:
                result["index"] = scan.summary()
                if args.save_index is not None:
                    result["index"]["fingerprint_seconds"] = index_file.save(
                        scan, disk, args.part, args.save_index
                    )
    elif args.command in ("extents", "check-image"):
        from contextlib import closing, nullcontext
        from . import index_file
        from .extents import file_extents
        from .picture import check_image

        disk = _source(args)
        with (
            closing(index_file.load(disk, args.part, args.load_index))
            if args.load_index is not None
            else nullcontext()
        ) as scan:
            opts = dict(stream_id=args.stream_id, scan=scan)
            if args.command == "check-image":
                result = check_image(
                    disk, args.entry_offset, args.part, thumbnail=args.thumbnail, **opts
                )
            else:
                result = file_extents(
                    disk,
                    args.entry_offset,
                    args.part,
                    file_offset=args.file_offset,
                    skip=args.skip,
                    limit=args.limit,
                    **opts,
                )
    elif args.command == "streams":
        from .catalog import list_streams

        result = list_streams(
            _source(args),
            args.entry_offset,
            args.part,
            skip=args.skip,
            limit=args.limit,
        )
    elif args.command == "preview":
        from .preview import preview

        result = preview(
            _source(args),
            args.entry_offset,
            args.part,
            length=args.length,
            file_offset=args.file_offset,
            stream_id=args.stream_id,
        )
    elif args.command == "allocation":
        from .allocation import assess

        result = assess(
            _source(args),
            args.entry_offset,
            args.part,
            stream_id=args.stream_id,
        )
    elif args.command == "testdisk":
        print(backend.list_image(args.path))
        return
    elif args.command == "photorec":
        process, folder = backend.recover(args.path, args.destination)
        print(folder, flush=True)
        sys.exit(process.wait())
    else:
        try:
            from .gui import launch
        except ModuleNotFoundError as exc:
            if exc.name != "wx":
                raise
            parser.error(
                "缺少 wxPython，请用 uv run python -m opendisk 启动，或使用 list / image 子命令"
            )
        launch()
        return
    # Windows pipes may use a legacy code page. JSON escapes preserve names
    # and content even when the output encoding cannot represent them.
    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(result, ensure_ascii=True, indent=2, default=str))

    if args.command in (*REPAIR_COMMANDS, "restore-gpt", *RECOVERY_COMMANDS) and result["status"] == "blocked":
        sys.exit(1)
    if args.command == "deep-scan":
        if result["cancelled"] or result.get("export", {}).get("cancelled"):
            sys.exit(130)
        if args.confirm is not None and result["export"]["counts"]["success"] != len(
            args.entries
        ):
            sys.exit(1)
    if args.command == "export":
        if result["cancelled"]:
            sys.exit(130)
        if args.confirm is not None and result["counts"]["success"] != len(
            result["items"]
        ):
            sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("操作已取消", file=sys.stderr)
        sys.exit(130)
    except (OSError, ValueError, TimeoutExpired) as exc:
        sys.exit(str(exc))
