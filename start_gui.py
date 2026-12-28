import sys

if (
    __name__ == "__main__"
    and len(sys.argv) == 3
    and sys.argv[1] == "--opendisk-picture-worker"
):
    from opendisk.picture_codec import worker_main

    sys.exit(worker_main(sys.argv[2]))

from opendisk.gui import launch, Frame


def smoke_test(
    fixture=None,
    *,
    check_index=False,
    check_extents=False,
    check_search=False,
    check_picture=False,
    check_discovery=False,
    check_export=False,
    check_smartctl=False,
    check_deep=False,
    check_map=False,
    check_repair=False,
    check_snapshot=False,
    check_edit=False,
    actions_sector=None,
    batch=False,
    recovery=None,
    check_virtual=False,
    compare_with=None,
    wizard=None,
):
    """Check the frozen UI without enumerating devices.

    Picture checks use the synthetic exFAT gallery. Search uses test_search.tree. Other NTFS workflows
    require the first file to have a readable ADS.
    """
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import time
    import wx
    from opendisk import image

    app = wx.App(False)
    frame = Frame(load_devices=False)
    if check_index or check_smartctl:
        # Exercise the real wx controls off screen and avoid blocking on an
        # unexpected warning in a non-interactive test environment.
        frame.SetPosition((-32000, -32000))
        wx.MessageBox = lambda *a, **kw: wx.ID_CANCEL
    frame.Show()
    deadline = time.monotonic() + (
        90 if actions_sector else 55 if check_picture or check_deep or check_virtual or check_edit else 15
    )
    passed = False

    def check():
        nonlocal passed
        try:
            passed = (
                frame.IsShown()
                and frame.tabs.GetPageCount() == 4
                and frame.GetMenuBar().GetMenuCount() >= 5
            )
            if passed and check_smartctl:
                passed = False
                frame.check_smartctl()
                while not frame.report.GetValue() and time.monotonic() < deadline:
                    app.Yield()
                    time.sleep(0.02)
                report = frame.report.GetValue()
                passed = (
                    frame.tabs.GetSelection() == 3
                    and "smartctl 7.5 r5714" in report
                    and '"executed": true' in report
                    and '"device_access": false' in report
                )
                return
            if passed and actions_sector:
                passed = False
                passed = smoke_disk_actions(frame, actions_sector, deadline, batch=batch, recovery=recovery)
                return
            if passed and fixture:
                passed = False
                if check_edit:
                    passed = smoke_gpt_edit(frame, fixture, deadline)
                    return
                if check_snapshot:
                    passed = smoke_gpt_snapshot(frame, fixture, deadline)
                    return
                if check_virtual:
                    passed = smoke_virtual_gpt(frame, fixture, deadline)
                    return
                if check_repair:
                    try:
                        passed = smoke_gpt_repair(frame, fixture, deadline)
                    except (OSError, ValueError):
                        return
                    return
                if compare_with:
                    frame.disks = [image.inspect(fixture), image.inspect(compare_with)]
                elif check_map:
                    from opendisk.partition_map import open_for_display

                    frame.disks = [open_for_display(fixture), image.inspect(fixture)]
                else:
                    frame.disks = [image.inspect(fixture)]
                frame.sources.rebuild()
                frame.select(0)

                def wait(ready):
                    while not ready() and time.monotonic() < deadline:
                        app.Yield()
                        time.sleep(0.01)
                    return ready()

                if compare_with:
                    passed = smoke_compare(frame, wait)
                    return
                if check_map:
                    passed = smoke_map(frame, wait)
                    return
                if wizard:
                    passed = smoke_wizard(frame, wizard, wait, deadline)
                    return
                if check_deep:
                    passed = smoke_deep(frame, wait)
                    return
                if check_discovery:
                    disk = frame.disk

                    def drive_search():
                        dialog = frame.discovery_dialog
                        if not dialog or not dialog.IsModal():
                            return
                        if time.monotonic() >= deadline:
                            dialog.EndModal(wx.ID_CANCEL)
                            return
                        if dialog.pending:
                            wx.CallLater(35, drive_search)
                        elif not dialog.batch:
                            dialog.start.ChangeValue("8192")
                            dialog.end.ChangeValue(str(disk.size))
                            dialog.run()
                            wx.CallLater(35, drive_search)
                        elif (
                            dialog.listing.GetItemCount() == 2
                            and dialog.browse.IsEnabled()
                        ):
                            dialog.open_volume()
                        else:
                            dialog.EndModal(wx.ID_CANCEL)

                    wx.CallLater(60, drive_search)
                    frame.find_volumes()
                    if (
                        not wait(lambda: frame.search_stop is None)
                        or not frame.candidate
                        or not frame.records
                    ):
                        return
                    panel = frame.records
                    if not (
                        frame.candidate.volume_start == 8192
                        and panel.total == 3
                        and not frame.save_btn.IsEnabled()
                    ):
                        return
                    frame.query.SetValue("报告.txt")
                    frame.files()
                    if not wait(lambda: frame.search_stop is None):
                        return
                    panel = frame.records
                    if (
                        len(panel.visible) != 1
                        or panel.visible[0]["entry_offset"] != 8192 + 38 * 512
                    ):
                        return
                    panel.load_preview()
                    if not wait(
                        lambda: panel.pending is None
                    ) or not panel.content.GetValue().endswith("test"):
                        return
                    frame.release_index()
                    passed = (
                        frame.disk is disk
                        and not disk.parts
                        and disk.style == "RAW"
                        and frame.candidate is None
                        and not frame.records
                    )
                    return
                frame.browse_files()
                if not wait(lambda: frame.records is not None):
                    return
                if check_index:
                    if not wait(lambda: frame.search_stop is None):
                        return
                    with TemporaryDirectory() as folder:
                        target = Path(folder) / "smoke.odix"
                        expected = frame.records.rows
                        frame.save_index(target)
                        if (
                            not wait(lambda: frame.search_stop is None)
                            or not target.exists()
                        ):
                            return
                        frame.release_index()
                        if frame.records or frame.directory_index:
                            return
                        frame.load_index(target)
                        if not wait(lambda: frame.search_stop is None):
                            return
                        if not (
                            frame.directory_index
                            and frame.directory_index.loaded
                            and expected == frame.records.rows
                        ):
                            return
                        if check_export:
                            panel = frame.records
                            target = Path(folder) / "batch"
                            target.mkdir()
                            for i, row in enumerate(panel.visible):
                                if not row["directory"]:
                                    panel.listing.CheckItem(i, True)
                            if not wait(
                                lambda: len(panel.checked) == 2
                                and panel.export_btn.IsEnabled()
                            ):
                                return
                            results = []

                            def drive_export():
                                dialog = panel.export_dialog
                                if not dialog or not dialog.IsModal():
                                    return
                                if time.monotonic() >= deadline:
                                    dialog.cancel()
                                    dialog.EndModal(wx.ID_CANCEL)
                                    return
                                if dialog.pending:
                                    wx.CallLater(40, drive_export)
                                    return
                                if dialog.result is None and not results:
                                    results.append("review")
                                    dialog.review(target)
                                elif (
                                    dialog.plan
                                    and not dialog.commit.IsEnabled()
                                    and not list(target.iterdir())
                                ):
                                    results.append("confirm")
                                    with (target / "active.bin").open("xb") as injected:
                                        injected.write(b"keep")
                                    dialog.consent.SetValue(True)
                                    dialog.update()
                                    dialog.submit()
                                else:
                                    results.append(dialog.result)
                                    dialog.EndModal(wx.ID_CANCEL)
                                    return
                                wx.CallLater(40, drive_export)

                            wx.CallLater(60, drive_export)
                            panel.show_export()
                            passed = (
                                len(results) == 3
                                and results[-1]
                                and results[-1]["partial"]
                                and results[-1]["counts"]["success"] == 1
                                and results[-1]["counts"]["skipped"] == 1
                                and (target / "报告.txt").read_bytes() == b"test"
                                and (target / "active.bin").read_bytes() == b"keep"
                                and len(list(target.iterdir())) == 2
                            )
                            return
                        if check_picture:
                            panel = frame.records
                            restored = frame.directory_index
                            outcomes = []
                            for i in range(5):
                                panel.listing.Select(i)
                                if not wait(
                                    lambda: panel.listing.GetFirstSelected() == i
                                    and panel.picture_btn.IsEnabled()
                                ):
                                    return

                                def observe():
                                    dialog = panel.picture_dialog
                                    if not dialog or not dialog.IsModal():
                                        return
                                    if dialog.pending and time.monotonic() < deadline:
                                        wx.CallLater(40, observe)
                                        return
                                    try:
                                        if dialog.result:
                                            r = dialog.result
                                            bmp = dialog.bitmap.GetBitmap()
                                            dims = (
                                                (bmp.GetWidth(), bmp.GetHeight())
                                                if bmp.IsOk()
                                                else None
                                            )
                                            outcomes.append(
                                                (
                                                    r["format"],
                                                    r["status"],
                                                    r["reason"],
                                                    r["extension_matches"],
                                                    dims,
                                                )
                                            )
                                    finally:
                                        dialog.EndModal(wx.ID_CANCEL)

                                wx.CallLater(80, observe)
                                panel.show_picture()
                            passed = frame.directory_index is restored and outcomes == [
                                ("PNG", "decoded", "full_decode", False, (256, 160)),
                                ("JPEG", "decoded", "full_decode", True, (256, 160)),
                                ("JPEG", "decode_failed", "invalid_data", True, None),
                                ("PNG", "not_checked", "pixel_budget", True, None),
                                (None, "not_checked", "unsupported", None, None),
                            ]
                            return
                        if check_search:
                            from opendisk.search_dialog import SearchDialog

                            restored = frame.directory_index

                            def select_folder():
                                dlg = next(
                                    (
                                        w
                                        for w in wx.GetTopLevelWindows()
                                        if isinstance(w, SearchDialog) and w.IsModal()
                                    ),
                                    None,
                                )
                                if dlg is None:
                                    if time.monotonic() < deadline:
                                        wx.CallLater(30, select_folder)
                                    return
                                if time.monotonic() >= deadline:
                                    dlg.EndModal(wx.ID_CANCEL)
                                    return
                                t = dlg.tree
                                if not t.IsExpanded(dlg.root):
                                    t.Expand(dlg.root)
                                if not t.GetChildrenCount(dlg.root, False):
                                    wx.CallLater(30, select_folder)
                                    return
                                t.SelectItem(t.GetFirstChild(dlg.root)[0])
                                for key, value in dict(
                                    name="été",
                                    exclude="副本",
                                    extension=".TXT",
                                    max_size="4",
                                    modified_from="2024-02-29",
                                    modified_to="2024-02-29",
                                    descending=True,
                                ).items():
                                    dlg.fields[key].SetValue(value)
                                dlg.fields["sort"].SetStringSelection("修改时间")
                                dlg.apply()

                            wx.CallLater(50, select_folder)
                            frame.advanced_search()
                            if not wait(lambda: frame.search_stop is None):
                                return
                            view = frame.records
                            passed = (
                                frame.directory_index is restored
                                and frame.options.parent == "/文档"
                                and frame.options.sort == "modified"
                                and frame.options.descending
                                and view.total == len(view.visible) == 1
                                and view.visible[0]["entry_offset"] == 38 * 512
                                and view.listing.GetItemText(0, 5)
                                == "2024-02-29 00:00:00.0000002 UTC"
                                and view.listing.GetItemText(0, 6)
                                == "$STANDARD_INFORMATION"
                            )
                            return
                        frame.query.SetValue("sample.bin")
                        frame.files()
                        if not wait(lambda: frame.search_stop is None):
                            return
                        if frame.records.total != 1 or not frame.directory_index.loaded:
                            return
                panel = frame.records
                if not panel.ntfs or not panel.fetch_streams.IsEnabled():
                    return
                panel.load_streams()
                if (
                    not wait(lambda: panel.pending is None)
                    or not panel.streams.IsEnabled()
                ):
                    return
                panel.streams.SetSelection(1)
                panel.change_stream(None)
                panel.load_preview()
                passed = wait(
                    lambda: panel.pending is None
                ) and panel.content.GetValue().startswith("备用流 #")
                if passed and check_extents:
                    passed = False
                    if panel.streams.GetCount() < 3:
                        return
                    panel.streams.SetSelection(2)
                    panel.change_stream(None)
                    panel.file_offset.ChangeValue("513")

                    def drive():
                        dialog = panel.extent_dialog
                        if (
                            not dialog
                            or dialog.target is not None
                            or not dialog.IsModal()
                        ):
                            return
                        if time.monotonic() >= deadline:
                            dialog.EndModal(wx.ID_CANCEL)
                            return
                        if dialog.pending:
                            wx.CallLater(25, drive)
                        elif (
                            dialog.go.IsEnabled()
                            and dialog.result["layout"] == "fragmented"
                            and dialog.result["location"]["image_offset"]
                            == 90 * 512 + 1
                        ):
                            dialog.jump()
                            wx.CallLater(25, drive)
                        else:
                            dialog.EndModal(wx.ID_CANCEL)

                    wx.CallLater(100, drive)
                    panel.show_extents()
                    passed = (
                        frame.tabs.GetSelection() == 2
                        and frame.lba == 90
                        and wait(lambda: frame.output.GetStringSelection() == "62")
                    )
        finally:
            frame.Close()

    _timer = wx.CallLater(300, check)
    app.MainLoop()
    return 0 if passed and frame.closed else 1


def smoke_compare(frame, wait):
    """Compare two synthetic GPT images differing at the primary header CRC."""
    import wx

    left, right = frame.disks
    sector = right.sector
    if not frame.compare_btn.IsEnabled():
        return False

    def drive():
        dialog = frame.compare_dialog
        dialog.region.SetSelection(2)
        dialog.change()
        dialog.run()
        if wait(lambda: dialog.task is None) and dialog.report:
            data = dialog.report
            if (
                data["changed_bytes"] == 1 and data["total_runs"] == 1
                and data["runs"][0]["left"]["offset"] == left.sector + 16
                and dialog.to_right.IsEnabled()
            ):
                dialog.locate("right")
                return
        dialog.EndModal(wx.ID_CANCEL)

    wx.CallAfter(drive)
    frame.compare_images()
    return (
        frame.disk is right and frame.tabs.GetSelection() == 2 and frame.lba == 1
        and wait(lambda: len(frame.output.GetStringSelection()) == 2)
        and f"{sector + 16}" in frame.GetStatusBar().GetStatusText()
    )


def smoke_virtual_gpt(frame, fixture, deadline):
    """Check attached VHD preflight only. Never show or submit the dialog."""
    import time
    import wx
    from opendisk.gpt_repair_dialog import GPTRepairDialog

    with GPTRepairDialog(frame, vhd_path=fixture) as dialog:
        while dialog.pending and time.monotonic() < deadline:
            wx.GetApp().Yield()
            time.sleep(0.02)
        return bool(
            not dialog.pending
            and dialog.plan
            and dialog.plan["status"] == "ready"
            and dialog.device_number is not None
            and not dialog.consent.IsChecked()
            and not dialog.commit.IsEnabled()
            and not dialog.result
        )


def smoke_disk_actions(frame, sector, deadline, *, batch=False, recovery=None):
    """Drive real modal editors, always on a new private zero-filled file."""
    from hashlib import file_digest
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from zipfile import ZipFile
    import time
    import wx
    from opendisk import image, partition_map as pm, gpt_undo
    from opendisk.gpt_edit_dialog import CreateDialog

    mib = 1 << 20
    length = (40 if sector == 512 else 272) * mib
    with TemporaryDirectory() as profile, patch.dict("os.environ", LOCALAPPDATA=profile), TemporaryDirectory() as temp:
        path = Path(temp) / "exercise.img"
        if not recovery:
            with path.open("xb") as f:
                f.truncate(length + 3*mib)
        original = wx.MessageBox
        approvals = []

        def confirm(message, title, *args, **kwargs):
            if title == "保存更改" and str(path) in message:
                approvals.append(message)
                return wx.YES
            if sys.stderr:
                print(title, message, file=sys.stderr)
            return wx.NO

        def digest():
            with path.open("rb") as stream:
                return file_digest(stream, "sha256").digest()

        def interrupt_private_save(kind):
            # This test accepts no user-provided image or archive paths.
            from opendisk import fat_format, gpt_edit, gpt_init, gpt_repair, gpt_snapshot

            with path.open("xb") as stream:
                stream.truncate(length + 3*mib if kind in ("format", "batch") else 8*mib)
            disk = image.raw_source(path, sector)
            init = gpt_init.preflight(disk)
            if kind == "init":
                save, args = gpt_init.execute, (disk, init["confirmation"])
                backup = Path(init["backup_path"])
            else:
                gpt_init.execute(disk, init["confirmation"])
                # Both halves of the old first FAT must differ from a fresh one.
                with path.open("r+b") as stream:
                    stream.seek(mib)
                    stream.write(b"A"*mib)
                disk = image.raw_source(path, sector)
                ops = [dict(action="create", start=mib, length=4*mib if kind == "edit" else length)]
                if kind == "batch":
                    ops.append(dict(action="format", create_index=1, label="EXERCISE"))
                plan = gpt_edit.begin(disk, local=True).plan(ops)
                save, args = gpt_edit.save, (disk, ops, plan.confirmation(disk))
                backup = plan.backup_path(disk)
                if kind == "format":
                    save(*args)
                    disk = image.raw_source(path, sector)
                    target = disk, plan.queue[0]["slot"], plan.queue[0]["partition_guid"], "EXERCISE"
                    fmt = fat_format.preflight(*target)
                    save, args = fat_format.execute, (*target, fmt["confirmation"])
                    backup = Path(fmt["backup_path"])
            before = digest()

            def interrupt(stream, disk, current, expected, changes, *, journal, **kwargs):
                stop = "fat1" if kind in ("format", "batch") else "backup_header"
                for name, offset, _, data in changes:
                    journal.intent(offset, data)
                    if name == stop:
                        # The GPT CRC fields are on opposite sides of byte 32.
                        cut = len(data)//2 if name == "fat1" else 32
                        gpt_repair._write(stream, offset, data[:cut])
                        raise OSError("模拟写入中断")
                    gpt_repair._write(stream, offset, data)

            with patch.object(gpt_snapshot, "_apply_changes", interrupt):
                try:
                    save(*args)
                except OSError as exc:
                    if "模拟写入中断" not in str(exc):
                        raise
                else:
                    raise ValueError("未模拟写入中断")
            return before, backup

        def fill_form():
            form = next((w for w in wx.GetTopLevelWindows()
                         if isinstance(w, CreateDialog) and w.IsModal()), None)
            if not form:
                if time.monotonic() < deadline:
                    wx.CallLater(35, fill_form)
                return
            try:
                if form.format_check.IsChecked():
                    raise ValueError("新建分区必须默认不格式化")
                form.name_field.SetValue("练习")
                form.unit.SetSelection(0)
                form.amount.SetValue(str(length // mib))
                form.format_check.SetValue(True)
                form.update_format()
                form.label.SetValue("opendisk")
                form.accept()
            finally:
                if not form.operations and form.IsModal():
                    form.EndModal(wx.ID_CANCEL)

        def step(action):
            stage = "input"
            outcome = []

            def drive():
                nonlocal stage
                dialog = frame.repair_dialog
                if not dialog or not dialog.IsModal():
                    return
                try:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(action)
                    if not dialog.pending:
                        if stage == "input":
                            if action == "edit":
                                dialog.render([dict(action="create", start=mib, length=length, name="练习")])
                            elif action == "create_format":
                                if not dialog.add_btn.IsEnabled():
                                    raise ValueError(dialog.status.Value)
                                wx.CallLater(35, fill_form)
                                dialog.create()
                                if dialog.queue.ItemCount != 2 or dialog.queue.GetItemText(1, 5) != "OPENDISK":
                                    raise ValueError(f"预览错误 {dialog.ops} {dialog.status.Value}")
                                if digest() != before or set(path.parent.iterdir()) != files:
                                    raise ValueError("保存前镜像或目录发生变化")
                            else:
                                if action == "init":
                                    dialog.sector.SetSelection(0 if sector == 512 else 1)
                                elif action == "recovery":
                                    dialog.sector.SetSelection(0 if sector == 512 else 1)
                                    dialog.snapshot.SetValue(str(backup))
                                elif action == "format":
                                    if dialog.part.Selection != 0:
                                        raise ValueError(dialog.status.Value)
                                    dialog.label.SetValue("OPENDISK")
                                elif action == "batch":
                                    if (dialog.snapshot.Value, dialog.proof.Value) != receipt:
                                        raise ValueError("未自动填入本批备份和凭据")
                                    dialog.proof.SetValue("")
                                dialog.preview()
                            stage = "inspect" if action == "batch" else "preview"
                        elif stage == "inspect":
                            if (dialog.plan or dialog.save_btn.IsEnabled() or dialog.queue.ItemCount != 2
                                    or dialog.queue.GetItemText(0) != "撤销格式化"):
                                raise ValueError(dialog.status.Value)
                            dialog.proof.SetValue(receipt[1])
                            dialog.preview()
                            stage = "preview"
                        elif stage == "preview":
                            if not dialog.plan or not dialog.save_btn.IsEnabled() or not dialog.queue.ItemCount:
                                raise ValueError(dialog.status.Value)
                            if action == "batch" and (
                                not dialog.plan["payload_verified"] or not dialog.plan["proof_verified"]
                                or digest() != saved or set(path.parent.iterdir()) != files | {backup}
                            ):
                                raise ValueError("撤销预览未通过核验或修改了镜像")
                            if action == "recovery" and (
                                not dialog.plan["journal_verified"] or not dialog.plan["payload_verified"]
                                or dialog.plan.get("operation", "batch") != kind
                                or not any(r["state"] == "partial" for r in dialog.plan["regions"])
                                or digest() != interrupted or set(path.parent.iterdir()) != files
                            ):
                                raise ValueError("中断诊断未识别半写入，或预览修改了镜像")
                            dialog.save()
                            stage = "verify"
                        else:
                            if not dialog.result or not dialog.result["verified"]:
                                raise ValueError(dialog.status.Value)
                            outcome.append(dialog.result)
                            dialog.EndModal(wx.ID_OK)
                            return
                    wx.CallLater(35, drive)
                except Exception as exc:
                    if sys.stderr:
                        print(action, stage, exc, file=sys.stderr)
                    dialog.EndModal(wx.ID_CANCEL)

            wx.CallLater(35, drive)
            if action in ("edit", "create_format"):
                frame.edit_gpt()
            elif action == "init":
                if not frame.init_btn.IsShown() or not frame.init_btn.IsEnabled():
                    return False
                frame.init_btn.GetEventHandler().ProcessEvent(
                    wx.CommandEvent(wx.EVT_BUTTON.typeId, frame.init_btn.GetId())
                )
            elif action == "format":
                region = next(r for r in pm.regions(frame.disk) if r.index == 0)
                dict(frame.graph.menu_items(region))["FAT32 快速格式化…"]()
            else:
                frame.disk_action(action)
            return bool(outcome and frame.disk and frame.disk.path == path)

        wx.MessageBox = confirm
        try:
            if recovery:
                kinds = ("edit", "init", "format") if recovery == "single" else ("batch",)
                for kind in kinds:
                    path = Path(temp) / f"{kind}.img"
                    before, backup = interrupt_private_save(kind)
                    interrupted, files = digest(), set(path.parent.iterdir())
                    frame.disks = [image.inspect(path, sector)]
                    frame.sources.rebuild()
                    frame.select(0)
                    approvals.clear()
                    if (interrupted == before or not step("recovery") or len(approvals) != 1
                            or str(backup) not in approvals[0] or not backup.is_file()
                            or digest() != before or len(set(path.parent.iterdir()) - files) != 1):
                        return False
                    if kind == "init":
                        if frame.disk.style != "RAW" or frame.disk.parts or not frame.can_disk_action("init"):
                            return False
                    elif not frame.disk.gpt_health["mirror_agreement"] or len(frame.disk.parts) != int(kind == "format"):
                        return False
                return True
            frame.disks = [image.inspect(path)]
            frame.sources.rebuild()
            frame.select(0)
            if (not step("init") or frame.disk.sector != sector or frame.disk.parts
                    or not frame.edit_btn.IsShown() or frame.init_btn.IsShown()):
                return False
            if batch:
                before, files = digest(), set(path.parent.iterdir())
                approvals.clear()
                if not step("create_format") or len(approvals) != 1 or "FAT32" not in approvals[0]:
                    return False
                added = set(path.parent.iterdir()) - files
                if len(added) != 1 or frame.undo_receipts or not frame.disk.gpt_health["mirror_agreement"]:
                    return False
                backup = added.pop()
                with ZipFile(backup) as archive:
                    if not (
                        backup.suffix == ".odbak" and archive.testzip() is None
                        and set(archive.namelist()) == {"manifest.json", "gpt.bin", "fat32-1.bin"}
                        and len(frame.disk.parts) == 1
                        and pm.filesystem(frame.disk.parts[0]) == "FAT32?"
                        and frame.disk.parts[0].size == length
                    ):
                        return False
                receipt = frame.batch_receipts[frame.disk.identity[:2]]
                saved = digest()
                approvals.clear()
                return (
                    receipt[0] == str(backup) and step("batch")
                    and len(approvals) == 1 and "撤销 FAT32 快速格式化" in approvals[0]
                    and not frame.disk.parts and frame.disk.gpt_health["mirror_agreement"]
                    and not frame.batch_receipts and digest() == before and backup.is_file()
                    and len(set(path.parent.iterdir()) - files) == 2
                )
            if not step("edit") or not step("undo") or frame.disk.parts or not step("edit"):
                return False
            receipt = frame.undo_receipts[frame.disk.identity[:2]]
            if not step("format") or pm.filesystem(frame.disk.parts[0]) != "FAT32?":
                return False
            try:
                gpt_undo.preflight(frame.disk, *receipt)
            except ValueError as exc:
                return "分区表外" in str(exc)
            return False
        finally:
            wx.MessageBox = original


def smoke_gpt_edit(frame, fixture, deadline):
    """Only edit a new private copy of tests/test_gpt_edit.synthetic()."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import time
    import wx
    from opendisk import image
    from opendisk.gpt_edit_dialog import EditDialog

    def wait(done):
        while not done() and time.monotonic() < deadline:
            wx.GetApp().Yield()
            time.sleep(0.01)
        return done()

    source = image.raw_source(fixture)
    if source.size != 16 << 20:
        return False
    with image.open_image(source) as stream:
        original = image.read_at(stream, 0, source.size)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "synthetic.raw"
        with path.open("xb") as stream:
            stream.write(original)
        disk = image.inspect(path)
        frame.disks = [disk]
        frame.sources.rebuild()
        frame.select(0)
        if not frame.edit_btn.IsEnabled():
            return False
        with EditDialog(frame) as dialog:
            if not wait(lambda: not dialog.pending) or not dialog.plan:
                return False
            if len(dialog.rows) != 5 or dialog.rows[1]["slot"] != 8:
                return False
            dialog.mark(1)
            dialog.delete()
            dialog.render([*dialog.ops, dict(
                action="create", start=3 << 20, length=5 << 20, name="新分区"
            )])
            if (dialog.queue.ItemCount != 2 or not dialog.save_btn.IsEnabled()
                    or path.read_bytes() != original or list(path.parent.iterdir()) != [path]):
                return False
            previous = wx.MessageBox
            try:
                wx.MessageBox = lambda msg, title, *args: (
                    wx.YES if title == "保存更改" and frame.disk is disk else wx.NO
                )
                dialog.save()
            finally:
                wx.MessageBox = previous
            if not wait(lambda: not dialog.pending) or not dialog.result:
                return False
            n = disk.sector
            return (
                dialog.result["verified"] and not dialog.save_btn.IsEnabled()
                and Path(dialog.result["backup_path"]).is_file()
                and frame.disk and frame.disk.gpt_health["mirror_agreement"]
                and frame.disk.parts[0].offset == 3 << 20
                and frame.disk.parts[0].size == 5 << 20
                and frame.disk.parts[0].name == "新分区"
                and path.read_bytes()[2*n+16384:-n-16384] == original[2*n+16384:-n-16384]
                and wait(lambda: frame.output.GetValue())
            )


def smoke_gpt_snapshot(frame, fixture, deadline):
    """Exercise the packaged dialog only on a newly created disposable copy."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import time
    import wx
    from opendisk import image, gpt_snapshot
    from opendisk.gpt_snapshot_dialog import SnapshotDialog

    def wait(done):
        while not done() and time.monotonic() < deadline:
            wx.GetApp().Yield()
            time.sleep(0.01)
        return done()

    source = image.raw_source(fixture)
    if not 0 < source.size <= 1 << 20:
        return False
    with image.open_image(source) as stream:
        good = image.read_at(stream, 0, source.size)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "synthetic.raw"
        with path.open("xb") as output:
            output.write(good)
        disk = image.inspect(path)
        snap = path.with_suffix(".odgpt")
        saved = gpt_snapshot.backup(disk, snap)
        n = disk.sector
        damaged = bytearray(good)
        damaged[n + 16] ^= 1
        damaged[-n + 16] ^= 1
        path.write_bytes(damaged)
        frame.disks = [image.inspect(path)]
        frame.sources.rebuild()
        frame.select(0)
        if not frame.snapshot_btn.IsEnabled():
            return False
        with SnapshotDialog(frame) as dialog:
            dialog.digest.SetValue(saved["snapshot_sha256"])
            dialog.start("review", snap)
            if not wait(lambda: not dialog.pending) or not dialog.plan or dialog.commit.IsEnabled():
                return False
            dialog.consent.SetValue(True)
            dialog.update()
            dialog.submit()
            return (
                wait(lambda: not dialog.pending) and dialog.result
                and dialog.result["status"] == "restored" and path.read_bytes() == good
                and wait(lambda: frame.output.GetValue())
                and not dialog.commit.IsEnabled()
            )


def smoke_gpt_repair(frame, fixture, deadline):
    """Only the private temporary copy may ever reach the write dialog."""
    import time
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import wx
    from opendisk import image

    if image.regular(fixture).stat().st_size > 1 << 20:
        return False
    source = image.inspect(fixture)
    with image.open_image(source) as stream:
        if source.size > 1 << 20:
            return False
        before = image.read_at(stream, 0, source.size)
    with TemporaryDirectory() as folder:
        target = Path(folder) / "test.img"
        with target.open("xb") as stream:
            stream.write(before)
        frame.disks = [image.inspect(target)]
        frame.sources.rebuild()
        frame.select(0)
        if not frame.repair_btn.IsEnabled():
            return False
        submitted = verified = False

        def click(button):
            button.GetEventHandler().ProcessEvent(
                wx.CommandEvent(wx.EVT_BUTTON.typeId, button.Id)
            )

        def drive():
            nonlocal submitted, verified
            dialog = frame.repair_dialog
            if not dialog or not dialog.IsModal():
                return
            if dialog.pending:
                wx.CallLater(30, drive)
                return
            if submitted:
                verified = bool(
                    dialog.result
                    and dialog.result["status"] == "repaired"
                    and Path(dialog.result["backup_path"]).is_file()
                    and not dialog.commit.IsEnabled()
                    and frame.disk
                    and frame.disk.gpt_health
                    and frame.disk.gpt_health["mirror_agreement"]
                )
            elif (
                dialog.plan
                and not dialog.commit.IsEnabled()
                and target.read_bytes() == before
                and list(target.parent.iterdir()) == [target]
            ):
                dialog.consent.SetValue(True)
                dialog.consent.GetEventHandler().ProcessEvent(
                    wx.CommandEvent(wx.EVT_CHECKBOX.typeId, dialog.consent.Id)
                )
                submitted = True
                click(dialog.commit)
                wx.CallLater(30, drive)
                return
            dialog.EndModal(wx.ID_CANCEL)

        wx.CallLater(40, drive)
        click(frame.repair_btn)
        while not frame.output.GetValue() and time.monotonic() < deadline:
            wx.GetApp().Yield()
            time.sleep(0.01)
        return (
            verified
            and bool(frame.output.GetValue())
            and target.read_bytes() != before
        )


def smoke_map(frame, wait):
    """Use the synthetic primary + EBR image in test_partition_map."""
    import wx
    from opendisk.image import Volume

    graph = frame.graph

    def click(index, start, event=wx.EVT_LEFT_DOWN):
        rect = next(
            rect
            for r, rect in graph.boxes()
            if r.index == index and r.start == start * 512
        )
        mouse = wx.MouseEvent(event.typeId)
        mouse.SetPosition(wx.Point(rect.x + rect.width // 2, rect.y + 5))
        mouse.SetEventObject(graph)
        graph.GetEventHandler().ProcessEvent(mouse)

    for arrow, target in zip(reversed(graph.arrows), (1, 0)):
        arrow.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, arrow.Id)
        )
        if frame.index != target:
            return False
    click(0, 8, wx.EVT_MOTION)
    if "使用率未知" not in graph.GetToolTipText():
        return False
    # Simulate an inventory snapshot on the primary entry only, in memory.
    primary = frame.disk.parts[0]
    primary.volume = Volume(filesystem="NTFS", capacity=32768, free=24576)
    frame.select(0, 0)
    click(0, 8, wx.EVT_MOTION)
    if "25%" not in graph.GetToolTipText():
        return False
    region = next(r for r, _ in graph.boxes() if r.index == 0)
    width, height = graph.FromDIP(400), graph.FromDIP(74)
    bitmap = wx.Bitmap(width + 1, height)
    dc = wx.MemoryDC(bitmap)
    graph.draw_region(dc, region, wx.Rect(0, 0, width + 1, height))
    dc.SelectObject(wx.NullBitmap)
    pixels = bitmap.ConvertToImage()
    edge = (width + 2) // 4
    y = height - graph.FromDIP(8)
    if pixels.GetGreen(edge - 1, y) >= pixels.GetGreen(edge, y):
        return False
    primary.volume = None
    frame.select(0)
    click(None, 161)
    if not frame.gap or frame.gap.end != 173 * 512 or frame.browse.IsEnabled():
        return False
    click(1, 173)
    if (
        frame.lba != 173
        or frame.parts.GetFirstSelected() != 1
        or frame.sources.GetSelection() != frame.sources.items[0, 1]
    ):
        return False
    click(1, 173, wx.EVT_LEFT_DCLICK)
    if not wait(lambda: frame.search_stop is None) or not frame.records:
        return False
    index = frame.directory_index
    click(1, 173)
    return bool(
        frame.tabs.GetSelection() == 1
        and frame.directory_index is index
        and index.info["filesystem"] == "NTFS"
    )


def smoke_deep(frame, wait):
    """Resume a split signature, inspect evidence and open local preflight only."""
    import wx
    from tempfile import TemporaryDirectory
    from pathlib import Path

    observations = []

    def click(ctrl):
        assert ctrl.IsEnabled()
        ctrl.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, ctrl.GetId())
        )

    def review():
        dialog = frame.deep_dialog.export_dialog
        try:
            with TemporaryDirectory() as target:
                dialog.review(Path(target))
                assert wait(lambda: dialog.pending is None)
                assert dialog.result["counts"]["ready"] == 1
                assert not dialog.commit.IsEnabled() and not list(
                    Path(target).iterdir()
                )
                observations.append(True)
        finally:
            dialog.EndModal(wx.ID_CANCEL)

    def drive():
        d = frame.deep_dialog
        try:
            d.budget.ChangeValue("512")
            click(d.first)
            assert wait(lambda: d.pending is None)
            assert d.token.GetValue() and d.batch.report["next_offset"] == 505
            d.budget.ChangeValue("8192")
            click(d.more)
            assert wait(lambda: d.pending is None)
            r = d.batch.report
            assert r["complete"] and r["batch_start"] == 505 and not d.token.GetValue()
            assert d.listing.GetItemCount() == 4
            assert [row["status"] for row in r["candidates"]] == [
                "decoded",
                "decoded",
                "signature",
                "partial",
            ]
            assert d.listing.GetItemText(0, 0) == "510"
            d.listing.CheckItem(2, True)
            assert not d.checked and not d.save.IsEnabled()
            d.listing.CheckItem(0, True)
            assert wait(lambda: d.save.IsEnabled())
            wx.CallLater(70, review)
            click(d.save)
            observations.append(d.task.done())
        finally:
            d.dismiss()

    wx.CallLater(70, drive)
    click(frame.deep_btn)
    return (
        observations == [True, True]
        and not frame.deep_dialog
        and not frame.directory_index
    )


def smoke_wizard(frame, scenario, wait, deadline):
    """Drive the real modal controls on generated fixtures with device enumeration disabled."""
    import time
    import wx
    from opendisk import wizard
    from opendisk.jobs import resources

    if scenario not in wizard.TITLES or not frame.wizard_btn.IsEnabled():
        return False
    expected = 38 * 512 + (8192 if scenario == "lost" else 0)
    checked = []

    def click(button):
        assert button.IsEnabled()
        button.GetEventHandler().ProcessEvent(
            wx.CommandEvent(wx.EVT_BUTTON.typeId, button.GetId())
        )

    def choose():
        d = frame.wizard_dialog.discovery
        if not d or not d.IsModal():
            return
        if time.monotonic() >= deadline:
            d.dismiss(None)
        elif d.pending:
            wx.CallLater(40, choose)
        elif not d.batch:
            d.start.ChangeValue("8192")
            d.end.ChangeValue(str(frame.disk.size))
            click(d.find)
            wx.CallLater(40, choose)
        elif d.listing.GetItemCount() == 2 and d.browse.IsEnabled():
            click(d.browse)
        else:
            d.EndModal(wx.ID_CANCEL)

    def run():
        d = frame.wizard_dialog
        if not d or not d.IsModal():
            return
        try:
            d.scenarios.SetSelection(tuple(wizard.TITLES).index(scenario))
            d.scenarios.GetEventHandler().ProcessEvent(
                wx.CommandEvent(wx.EVT_RADIOBOX.typeId, d.scenarios.Id)
            )
            if scenario == "lost":
                wx.CallLater(50, choose)
            click(d.forward)
            assert wait(lambda: d.pending is None)
            assert d.book.GetSelection() == 1 and d.result["scenario"] == scenario
            assert d.rows[0]["entry_offset"] == expected
            if scenario == "damaged":
                assert (
                    d.rows[0]["unlinked"] and d.result["filters"]["group"] == "unlinked"
                )
            if scenario == "lost":
                assert d.result["candidate"] and d.result["volume_offset"] == 8192
            if scenario == "deleted":
                assert d.rows[0]["deleted"] and len(d.rows) == 1
            click(d.view)
            assert wait(lambda: d.pending is None) and d.content.Value.endswith("test")
            d.listing.CheckItem(0, True)
            assert wait(lambda: d.forward.IsEnabled())
            click(d.forward)
            assert wait(lambda: d.pending is None)
            assert d.book.GetSelection() == 2 and d.items.GetItemCount() == 1
            report = d.result["checklist"]
            assert (
                report["ready_bytes"] == 4
                and not report["target_checked"]
                and not report["confirmation"]
            )
            assert report["items"][0]["entry_offset"] == expected
            checked.append(d.scan)
            click(d.expert)
        except Exception:
            if sys.stderr is not None:
                import traceback

                traceback.print_exc()
                print(d.status.Label, file=sys.stderr)
            d.dismiss()

    wx.CallLater(70, run)
    click(frame.wizard_btn)
    return bool(
        checked
        and wait(lambda: frame.search_stop is None)
        and frame.directory_index is checked[0]
        and frame.records
        and frame.records.visible[0]["entry_offset"] == expected
        and list(frame.records.checked) == [expected]
        and bool(frame.candidate) == (scenario == "lost")
        and frame.wizard_dialog is None
        and wait(
            lambda: not set(resources(frame.disk, frame.disks)).intersection(
                frame.pool.active
            )
        )
    )


if __name__ == "__main__":
    recovery_tests = {"--smoke-test-recovery": "batch", "--smoke-test-single-recovery": "single"}
    if sys.argv[1:2] and sys.argv[1] in ("--smoke-test-disk-actions", "--smoke-test-gpt-batch", *recovery_tests):
        if len(sys.argv) != 3 or sys.argv[2] not in ("512", "4096"):
            sys.exit(2)
        sys.exit(smoke_test(check_index=True, actions_sector=int(sys.argv[2]),
                            batch=sys.argv[1] == "--smoke-test-gpt-batch",
                            recovery=recovery_tests.get(sys.argv[1])))
    if sys.argv[1:2] == ["--smoke-test-compare"]:
        if len(sys.argv) != 4:
            sys.exit(2)
        sys.exit(smoke_test(sys.argv[2], check_index=True, compare_with=sys.argv[3]))
    if sys.argv[1:2] == ["--smoke-test-wizard"]:
        if len(sys.argv) != 4:
            sys.exit(2)
        sys.exit(smoke_test(sys.argv[3], check_index=True, wizard=sys.argv[2]))
    if sys.argv[1:] == ["--smoke-test-smartctl"]:
        sys.exit(smoke_test(check_smartctl=True))
    if sys.argv[1:2] in (
        ["--smoke-test-index"],
        ["--smoke-test-extents"],
        ["--smoke-test-search"],
        ["--smoke-test-picture"],
        ["--smoke-test-discovery"],
        ["--smoke-test-export"],
        ["--smoke-test-deep"],
        ["--smoke-test-map"],
        ["--smoke-test-gpt-repair"],
        ["--smoke-test-gpt-snapshot"],
        ["--smoke-test-gpt-edit"],
        ["--smoke-test-virtual-gpt"],
    ):
        if len(sys.argv) != 3 or not sys.argv[2]:
            sys.exit(2)
        sys.exit(
            smoke_test(
                sys.argv[2],
                check_index=True,
                check_extents=sys.argv[1] == "--smoke-test-extents",
                check_search=sys.argv[1] == "--smoke-test-search",
                check_picture=sys.argv[1] == "--smoke-test-picture",
                check_discovery=sys.argv[1] == "--smoke-test-discovery",
                check_export=sys.argv[1] == "--smoke-test-export",
                check_deep=sys.argv[1] == "--smoke-test-deep",
                check_map=sys.argv[1] == "--smoke-test-map",
                check_repair=sys.argv[1] == "--smoke-test-gpt-repair",
                check_snapshot=sys.argv[1] == "--smoke-test-gpt-snapshot",
                check_edit=sys.argv[1] == "--smoke-test-gpt-edit",
                check_virtual=sys.argv[1] == "--smoke-test-virtual-gpt",
            )
        )
    if sys.argv[1:2] == ["--smoke-test"]:
        if len(sys.argv) > 3:
            sys.exit(2)
        sys.exit(smoke_test(*sys.argv[2:]))
    launch()
