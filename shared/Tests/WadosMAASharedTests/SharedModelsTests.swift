import Foundation
import Testing

@testable import WadosMAAShared

@Suite struct ReceiptTests {
    @Test func parsesReceiptAndFillsCode() throws {
        let ok = try #require(RemoteReceipt(json: Data(#"{"ok":true,"message":"好","data":{"a":1}}"#.utf8)))
        #expect(ok.code == "ok")
        #expect(ok.dictionary["a"] as? Int == 1)
        let failed = try #require(RemoteReceipt(json: Data(#"{"ok":false,"code":"session_soon","message":"快开了"}"#.utf8)))
        #expect(failed.code == "session_soon")
        #expect(failed.data == nil)
        #expect(RemoteReceipt(json: Data("[]".utf8)) == nil)
    }

    @Test func decodeFailureKeepsDetail() {
        let receipt = RemoteReceipt(ok: true, code: "ok", message: "m", detail: nil, data: nil)
        #expect(throws: RemoteReceiptDecodeError.self) { try receipt.decoded(HealthStatus.self) }
    }
}

@Suite struct ConfigTests {
    @Test func changeMetaNamesIOS() {
        let meta = ChangeMeta(source: "ios", updatedAt: "2026-11-22T00:05:00+08:00")
        #expect(meta.text == "由 Wado's MAA (iOS) 于 11-22 00:05 改")
    }

    @Test func scheduleReportReadsBuiltInScheduler() throws {
        let json = #"""
            {"backend":"daemon","timezone":"Asia/Shanghai","depot_enabled":false,
             "sessions":{"am":{"time":"08:00","enabled":true,"cron":{}}},
             "jobs":{"daily_am":{"id":"daily_am","enabled":true,"next_run_at":"2026-11-23T08:00:00+08:00"}}}
            """#
        let report = try JSONDecoder().decode(ScheduleReport.self, from: Data(json.utf8))
        #expect(report.backend == "daemon")
        #expect(report.sessions["am"]?.time == "08:00")
        #expect(report.jobs?["daily_am"]?.enabled == true)
    }
}

@Suite struct TodayPlanTests {
    @Test func readsWeeklyAnnihilationProgress() throws {
        let json = #"""
            {"date":"2026-12-07","sessions":[],"task_names":{},
             "annihilation":{"current":370,"total":1800,"synced_at":"2026-12-07T08:00:57+08:00","done_today":true}}
            """#
        let plan = try JSONDecoder().decode(TodayPlan.self, from: Data(json.utf8))
        #expect(plan.annihilation == .init(current: 370, total: 1800, syncedAt: "2026-12-07T08:00:57+08:00", doneToday: true))
        #expect(plan.annihilation?.isFull == false)
        #expect(TodayPlan.Annihilation(current: 1800, total: 1800, syncedAt: "", doneToday: false).isFull)
    }

    @Test func olderBackendsWithoutProgressStillDecode() throws {
        for json in [#"{"date":"d","sessions":[],"task_names":{}}"#, #"{"date":"d","sessions":[],"task_names":{},"annihilation":null}"#] {
            let plan = try JSONDecoder().decode(TodayPlan.self, from: Data(json.utf8))
            #expect(plan.annihilation == nil)
        }
    }
}

@Suite struct RunProgressFileTests {
    @Test func readsDailyProgress() throws {
        let json = #"""
            {"kind":"daily","run_id":"r1","status":"running","started_at":"2026-11-22T08:00:00+08:00",
             "current":"fight",
             "steps":[{"key":"startup","label":"启动游戏","state":"done"},
                      {"key":"fight","label":"刷理智","state":"running","started_at":"2026-11-22T08:02:00+08:00"}],
             "fight":{"done":3,"estimate":7,"sanity":{"current":104,"max":208},
                      "drops":[{"name":"电极单元","count":2},{"name":"","count":9}]},
             "notes":[{"at":"2026-11-22T08:01:00+08:00","text":"重试了一次"},{"text":""}],
             "eta":"2026-11-22T08:30:00+08:00"}
            """#
        let file = try #require(RunProgressFile(data: Data(json.utf8)))
        #expect(file.steps.map(\.key) == ["StartUp", "Fight"])
        #expect(file.currentKey == "Fight")
        #expect(file.fightsDone == 3)
        #expect(file.fightEstimate == 7)
        #expect(file.sanity == .init(current: 104, max: 208))
        #expect(file.drops == [.init(name: "电极单元", count: 2)])
        #expect(file.notes.count == 1)
        #expect(file.eta != nil)
        #expect(file.copilot == nil)
    }

    @Test func readsCopilotProgress() throws {
        let json = #"""
            {"kind":"copilot","run_id":"c1","status":"running",
             "steps":[{"key":"TL-10:normal","label":"TL-10","state":"running"}],
             "copilot":{"done":1,"total":3,"current_stage":"TL-10","current_mode":"normal","elapsed_seconds":90}}
            """#
        let file = try #require(RunProgressFile(data: Data(json.utf8)))
        #expect(file.kind == "copilot")
        #expect(file.copilot == .init(done: 1, total: 3, currentStage: "TL-10", currentMode: "normal", elapsedSeconds: 90))
    }
}

@Suite struct SnapshotTests {
    @Test func oneBadFieldKeepsLockAndProgress() throws {
        let json = #"""
            {"lock":{"holder":"daily","detail":"早","pid":1,"since":"2026-11-22T08:00:00+08:00","run_id":"r1"},
             "last_run":{"status":"running","phase":"am"},
             "progress":{"kind":"daily","run_id":"r1","steps":[]},
             "today_plan":{"date":123},
             "schedule":null,"upstream":null,"copilot_auto_paused":true,
             "activity":null,"scheduler":{"jobs":{"daily_am":{"enabled":true}}},"resign":null,
             "errors":{"config":"bad"}}
            """#
        let snapshot = try #require(RemoteSnapshot(data: Data(json.utf8)))
        #expect(snapshot.lock?.runId == "r1")
        #expect(snapshot.lock?.name == "早场日常")
        #expect(snapshot.progress?.runId == "r1")
        #expect(snapshot.todayPlan == nil)
        #expect(snapshot.errors["today_plan"] != nil)
        #expect(snapshot.errors["config"] == "bad")
        #expect(snapshot.copilotAutoPaused == true)
        #expect(snapshot.scheduler?.jobs["daily_am"]?.enabled == true)
    }

    @Test func sseClearsLockAndUpdatesProgress() throws {
        var snapshot = RemoteSnapshot()
        snapshot.lock = LockHolder(holder: "daily", detail: nil, pid: nil, since: nil, runId: "r1")
        let clearedLock = snapshot.apply(SSEEvent(name: "lock", data: "null"))
        #expect(clearedLock)
        #expect(snapshot.lock == nil)
        let updated = snapshot.apply(SSEEvent(name: "progress", data: #"{"kind":"daily","run_id":"r2","steps":[]}"#))
        #expect(updated)
        #expect(snapshot.progress?.runId == "r2")
        let unknown = snapshot.apply(SSEEvent(name: "unknown", data: "{}"))
        #expect(!unknown)
    }

    @Test func sseUpdatesSchedule() throws {
        var snapshot = RemoteSnapshot()
        let updated = snapshot.apply(
            SSEEvent(
                name: "schedule",
                data: #"{"timezone":"Asia/Shanghai","sessions":{"am":{"time":"08:30","enabled":true,"plan_card_time":"08:20","daily_time":"08:30","cron":{}}},"jobs":{}}"#
            ))
        #expect(updated)
        #expect(snapshot.schedule?.sessions["am"]?.time == "08:30")
        #expect(snapshot.errors["schedule"] == nil)
    }

    @Test func historyPageSkipsBadRows() throws {
        let json = #"""
            {"items":[{"id":"a","phase":"am","status":"success","stage":"TL-9"},{"id":"b"},
                      {"id":"c","phase":"pm","status":"success","schema_version":99}],
             "total":3,"has_more":true}
            """#
        let page = try #require(HistoryPage(data: Data(json.utf8)))
        #expect(page.items.map(\.id) == ["a"])
        #expect(page.total == 3)
        #expect(page.hasMore)
    }
}

@Suite struct PairingTests {
    private let fingerprint = Data(repeating: 7, count: 32).base64EncodedString()

    @Test func acceptsValidPayload() throws {
        let text = #"{"lan_url":"https://192.168.50.2:18170","remote_url":"https://maa.example.com","spki_sha256":"\#(fingerprint)","full_token":"t"}"#
        let payload = try #require(PairingPayload(text: text))
        #expect(payload.lanURL.port == 18170)
        #expect(payload.fullToken == "t")
    }

    @Test func rejectsPlainHTTPAndBadFingerprint() {
        #expect(PairingPayload(text: #"{"lan_url":"http://192.168.50.2:18170","remote_url":"https://m.example.com","spki_sha256":"\#(fingerprint)"}"#) == nil)
        #expect(PairingPayload(text: #"{"lan_url":"https://192.168.50.2:18170","remote_url":"https://m.example.com","spki_sha256":"abc"}"#) == nil)
    }
}

@Suite struct SSEParserTests {
    @Test func parsesEventsAndIgnoresHeartbeat() {
        var parser = SSEParser()
        var events: [SSEEvent] = []
        for line in [": connected", "", "event: lock", #"data: {"a":1}"#, "", ": keepalive", "", "data: x", "data: y", ""] {
            if let event = parser.feed(line: line) { events.append(event) }
        }
        #expect(events == [SSEEvent(name: "lock", data: #"{"a":1}"#), SSEEvent(name: "message", data: "x\ny")])
    }
}

@Suite struct RunStageParserTests {
    @Test func tracksFightAndSanity() {
        var parser = RunStageParser(copilot: false, annihilationPlanned: true)
        #expect(parser.parse(line: "Fight Start") == .started(RunStage(key: "Annihilation", label: "剿灭", doing: "正在打剿灭")))
        #expect(parser.parse(line: "Fight Completed") == .completed(RunStage(key: "Annihilation", label: "剿灭", doing: "正在打剿灭")))
        #expect(parser.parse(line: "Fight Start") == .started(RunStage(key: "Fight", label: "刷理智", doing: "正在刷理智")))
        #expect(parser.parse(line: "Mission started (3 times, use 90 sanity)") == .missions(times: 3, sanity: 90))
        #expect(parser.parse(line: "Current sanity: 104/208") == .sanity(104))
    }
}

@Suite struct AppFieldTests {
    @Test func readsSanityAndNotify() throws {
        let json = #"{"sanity":{"current":11,"max":208,"measured_at":"2026-11-22T08:18:00+08:00","estimated_now":148},"notify":{"configured":true}}"#
        let snapshot = try #require(RemoteSnapshot(data: Data(json.utf8)))
        #expect(snapshot.sanity?.current == 11)
        #expect(snapshot.sanity?.max == 208)
        #expect(snapshot.sanity?.estimatedNow == 148)
        #expect(snapshot.sanity?.measuredAt != nil)
        #expect(snapshot.notify?.configured == true)
    }

    @Test func oldBackendHasNoSanityOrNotify() throws {
        let snapshot = try #require(RemoteSnapshot(data: Data("{}".utf8)))
        #expect(snapshot.sanity == nil)
        #expect(snapshot.notify == nil)
        #expect(snapshot.tls == nil)
    }

    @Test func readsResignAndTLS() throws {
        let json = #"""
            {"resign":{"status":"due","last_signed_at":"2026-11-23T21:34:12+08:00",
             "expiration_date":"2026-11-30T21:34:12+08:00","last_result":"skipped",
             "last_probe_detail":"手机不在局域网"},
             "tls":{"spki_sha256":"OLD=","not_after":"2031-11-23T09:51:25+08:00","days_remaining":1825.0,
             "next_spki_sha256":null}}
            """#
        let snapshot = try #require(RemoteSnapshot(data: Data(json.utf8)))
        #expect(snapshot.resign?.status == "due")
        #expect(snapshot.resign?.lastResult == "skipped")
        #expect(snapshot.resign?.lastProbeDetail == "手机不在局域网")
        #expect(snapshot.tls?.spkiSHA256 == "OLD=")
        #expect(snapshot.tls?.nextSPKISHA256 == nil)
        #expect(snapshot.tls?.daysRemaining == 1825)
        #expect(snapshot.errors.isEmpty)
    }

    @Test func stageCategoryFallsBackToName() throws {
        func row(_ json: String) throws -> CopilotStageRow {
            try JSONDecoder().decode(CopilotStageRow.self, from: Data(json.utf8))
        }
        #expect(try row(#"{"stage":"TL-1","category":"s"}"#).stageCategory == "s")
        #expect(try row(#"{"stage":"TL-EX-3"}"#).stageCategory == "ex")
        #expect(try row(#"{"stage":"TL-S-2"}"#).stageCategory == "s")
        #expect(try row(#"{"stage":"TL-9"}"#).stageCategory == "normal")
    }

    @Test func unstartedSessionRowsReadWithReasons() throws {
        // 守护进程补记的行：没有 finished_at / duration_seconds，多了 detail / recorded_at。
        let line = #"""
            {"schema_version":1,"id":"2026-11-28-pm-220000","kind":"daily","phase":"pm","stage":"","started_at":"2026-11-28T22:00:00+08:00","finished_at":null,"duration_seconds":null,"status":"failed","failure":"missed","detail":"到点时守护进程没在运行","plan_card":"missed","recorded_at":"2026-11-29T00:00:05+08:00"}
            {"schema_version":1,"id":"2026-11-28-am-080000","phase":"am","status":"failed","failure":"以后才有的原因"}
            """#
        let rows = RunHistory.parse(Data(line.utf8))
        #expect(rows.map(\.id) == ["2026-11-28-am-080000", "2026-11-28-pm-220000"])
        let missed = try #require(rows.last)
        #expect(missed.reason == "到点没有开始")
        #expect(missed.endedAt == nil)
        #expect(missed.startedAt != nil)
        #expect(rows.first?.reason == "")
        for failure in ["missed", "lock_conflict", "plan_card", "crashed", "unknown", "hot_update", "client_outdated"] {
            #expect(RunHistory.failureText[failure]?.isEmpty == false)
        }
    }

    @Test func copilotRecordKeepsWonAndTotal() throws {
        let record = try #require(
            RunRecord(row: [
                "id": .string("c1"), "phase": .string("copilot-c1"), "status": .string("success"),
                "won": .number(3), "total": .number(3),
            ]))
        #expect(record.isCopilot)
        #expect(record.won == 3)
        #expect(record.total == 3)
    }
}

@Suite struct CopilotManualTests {
    @Test func decodesManualPreview() throws {
        let json = #"""
            {"token":"0123456789ab","expires_at":"2026-12-06T12:30:00+08:00","notes":[],"blocker":"",
             "options":[{"key":"s42","kind":"list","title":"DS 全关","screen":"能看到这些关卡名的活动地图",
               "set":{"id":42,"name":"DS 全关","creator":"x","description":""},
               "jobs":[{"id":7,"title":"DS-1 低配","uploader":"u","stage":"DS-1","stage_id":"act1_01",
                        "modes":["normal","raid"],"gaps":[],"soft_gaps":["某干员 精二"],"perfect":true,
                        "views":12,"problem":"","cleared":false}],
               "selected":[7]}]}
            """#
        let preview = try JSONDecoder().decode(CopilotManualPreview.self, from: Data(json.utf8))
        let option = try #require(preview.options.first)
        #expect(option.isList)
        #expect(option.set?.id == 42)
        #expect(option.selected == [7])
        let job = try #require(option.jobs.first)
        #expect(job.usable && job.raid)
        #expect(job.allGaps == ["某干员 精二"])
    }

    @Test func noRaidStageClearedIsRedAndDone() throws {
        // SideStory 普通数字关没有突袭：普通打完就是红标、算这关打完（2026-12-11）。
        let json = #"""
            [{"stage":"DS-1","clear_state":"normal","last_failed":false,"pending":[],"raid":false},
             {"stage":"DS-EX-1","clear_state":"normal","last_failed":false,"pending":["raid"],"raid":true}]
            """#
        let stages = try JSONDecoder().decode([CopilotManualAreaStage].self, from: Data(json.utf8))
        #expect(stages[0].isNormalCleared && !stages[0].hasRaid && stages[0].isCleared)
        #expect(stages[1].isNormalCleared && stages[1].hasRaid && !stages[1].isCleared)
    }

    @Test func decodesManualMatchAreasAndStagePreview() throws {
        let matchJSON = #"""
            {"token":"0123456789ab","expires_at":"2026-12-10T12:30:00+08:00","cached_at":"2026-12-10T12:00:00+08:00",
             "notes":[],"blocker":"",
             "areas":[{"key":"ex","title":"EX","done":1,"todo":2,"total":3,"options":["s60-ex"],
               "stages":[
                 {"stage":"DS-EX-1","clear_state":"full","last_failed":false,"pending":[]},
                 {"stage":"DS-EX-2","clear_state":"normal","last_failed":false,"pending":["raid"]},
                 {"stage":"DS-EX-3","clear_state":"none","last_failed":true,"pending":["normal","raid"]}
               ]}],
             "options":[{"key":"s60-ex","kind":"list","title":"EX1-8 全关卡","area":"ex","runs_count":3,
               "set":{"id":60,"name":"EX1-8 全关卡","creator":"萨拉托加","description":""},
               "screen":"能看到这些关卡名的活动地图","selected":[11],
               "jobs":[{"id":11,"title":"EX-2","uploader":"萨拉托加","stage":"DS-EX-2","modes":["normal","raid"],
                        "runs":["raid"],"gaps":[],"soft_gaps":[],"perfect":true,"views":100,"problem":"","cleared":false,
                        "opers":[{"name":"塔露拉","char_id":"char_4247_oxi","skin_id":"char_4247_oxi@test#1","state":"ok","gap":""}]}]}]}
            """#
        let preview = try JSONDecoder().decode(CopilotManualPreview.self, from: Data(matchJSON.utf8))
        #expect(preview.cachedAt == "2026-12-10T12:00:00+08:00")
        let area = try #require(preview.areas?.first)
        #expect(area.key == "ex" && area.done == 1 && area.total == 3)
        #expect(area.stages.count == 3)
        #expect(area.stages[0].isFullCleared)
        #expect(area.stages[1].isNormalCleared)
        #expect(area.stages[2].lastFailed)
        // 旧后端不给 `raid`：按有突袭算，「普通已通」不算打完。
        #expect(area.stages[1].hasRaid && !area.stages[1].isCleared)
        let option = try #require(preview.options.first)
        #expect(option.area == "ex" && option.runsCount == 3)
        let op = try #require(option.jobs.first?.operatorList.first)
        #expect(op.charId == "char_4247_oxi" && op.skinId == "char_4247_oxi@test#1" && !op.isMissing && !op.isGap)

        let stageJSON = #"""
            {"token":"abcdef012345","stage":"DS-EX-3","option":"s0","blocker":"","notes":[],
             "jobs":[{"id":20,"title":"塔露拉单核","uploader":"玛恩纳自愿加班","stage":"DS-EX-3","modes":["normal","raid"],
                      "runs":["normal","raid"],"gaps":["能天使（未拥有）"],"soft_gaps":[],"perfect":false,"views":80,"problem":"","cleared":false,
                      "opers":[
                        {"name":"能天使","char_id":"char_103_angel","skin_id":"","state":"missing","gap":""},
                        {"name":"砾","char_id":"char_237_gravel","skin_id":"char_237_gravel#2","state":"gap","gap":"精2 60"}
                      ]}]}
            """#
        let stagePreview = try JSONDecoder().decode(CopilotManualStagePreview.self, from: Data(stageJSON.utf8))
        #expect(stagePreview.stage == "DS-EX-3" && stagePreview.option == "s0")
        let badJob = try #require(stagePreview.jobs.first)
        #expect(!badJob.isRunnable)
        #expect(badJob.operatorList[0].isMissing)
        #expect(badJob.operatorList[1].isGap && badJob.operatorList[1].gap == "精2 60")
    }
}
