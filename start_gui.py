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
    deadline = time.monotonic() + (55 if check_picture or check_deep else 15)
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
            if passed and fixture:
                passed = False
                if check_map:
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
    ):
        if len(sys.argv) != 3:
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
            )
        )
    if sys.argv[1:2] == ["--smoke-test"]:
        if len(sys.argv) > 3:
            sys.exit(2)
        sys.exit(smoke_test(*sys.argv[2:]))
    launch()
