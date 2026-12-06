//
//  ManualCopilotView.swift
//  Wado's MAA
//
//  手动抄作业：粘贴作业代码（单份或作业集）或匹配本期作业 → 勾要打的 → 开打。
//  和官方自动战斗一样不管怎么走到关卡：游戏先停在要求的界面，开打后先核对界面，不对就停。
//  不吃理智药、不借助战；练度不够的作业照样能勾，但缺什么标红。
//

import SwiftUI
import WadosMAAShared

struct ManualCopilotView: View {
    @Binding var mode: CopilotMode
    @Environment(RemoteStore.self) private var store
    @Environment(\.wmAccent) private var accent

    @State private var code = ""
    @State private var preview: CopilotManualPreview?
    @State private var optionKey: String?
    @State private var checked: Set<Int> = []
    /// 正在取作业时的那句话；nil = 没在取。
    @State private var loading: String?
    @State private var loadTask: Task<Void, Never>?
    @State private var loadID = 0
    @State private var working = false
    @State private var dispatchedToken: String?
    @State private var message: (ok: Bool, text: String)?
    /// 派出去还没开打的那一轮；开打了就交给顶部状态条（停也在那儿停）。
    private var pendingToken: String? {
        dispatchedToken.flatMap { store.copilotStarted($0) ? nil : $0 }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                PageHeader(title: "抄作业") {
                    CopilotModePicker(mode: $mode)
                }
                if let message {
                    NoticeLine(ok: message.ok, text: message.text) { self.message = nil }.padding(.bottom, 14)
                }
                HStack(alignment: .top, spacing: 16) {
                    VStack(alignment: .leading, spacing: 16) {
                        input
                        content
                    }
                    .frame(maxWidth: .infinity)
                    summary.frame(width: 270)
                }
            }
            .padding(.horizontal, 28)
            .padding(.top, 22)
            .padding(.bottom, 40)
        }
        .autoDismiss(message) { message = nil }
        .onDisappear { stopLoading() }
    }

    private var option: CopilotManualOption? {
        preview?.options.first { $0.key == optionKey } ?? preview?.options.first
    }

    // MARK: 输入

    private var input: some View {
        HStack(spacing: 8) {
            TextField("作业代码", text: $code)
                .textFieldStyle(.roundedBorder)
                .onSubmit { parse() }
            Button("搜索作业") { parse() }
                .buttonStyle(WMButtonStyle(kind: .accent))
                .disabled(code.trimmingCharacters(in: .whitespaces).isEmpty)
                .help("单份作业或作业集的代码都行")
            Button("匹配本期作业") { match() }
                .buttonStyle(WMButtonStyle())
                .help("按当期活动找作业集，练度能打的关多的排前面")
        }
        .disabled(store.readOnly || pendingToken != nil)
    }

    // MARK: 作业

    @ViewBuilder private var content: some View {
        if let loading {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text(loading).foregroundStyle(WM.f2)
                Spacer(minLength: 0)
                Button("取消") { stopLoading() }.buttonStyle(WMButtonStyle())
            }
            .frame(maxWidth: .infinity, alignment: .leading).padding(14).wmCard()
        } else if let preview, let option {
            HStack(alignment: .top, spacing: 16) {
                if preview.options.count > 1 {
                    optionList(preview.options).frame(width: 210)
                }
                jobList(option).frame(maxWidth: .infinity)
            }
        }
    }

    private func optionList(_ options: [CopilotManualOption]) -> some View {
        VStack(spacing: 4) {
            ForEach(options) { item in
                Button {
                    pick(item)
                } label: {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(item.title).fontWeight(.semibold).lineLimit(2)
                        Text(stagesText(item, ids: Set(item.selected))).font(.system(size: 11)).foregroundStyle(WM.f2)
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                    .background(
                        RoundedRectangle(cornerRadius: 9)
                            .fill(item.key == option?.key ? Color.white.opacity(0.09) : Color.clear))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(pendingToken != nil)
            }
        }
    }

    private func jobList(_ option: CopilotManualOption) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            SectionTitle(title: option.title)
            VStack(spacing: 0) {
                ForEach(Array(option.jobs.enumerated()), id: \.element.id) { index, job in
                    if index > 0 { RowDivider() }
                    jobRow(job, list: option.isList)
                }
            }
            .wmCard()
        }
    }

    private func jobRow(_ job: CopilotManualJob, list: Bool) -> some View {
        let on = checked.contains(job.id)
        return Button {
            if on { checked.remove(job.id) } else { checked.insert(job.id) }
        } label: {
            HStack(spacing: 12) {
                if list {
                    Image(systemName: on ? "checkmark.square.fill" : "square")
                        .font(.system(size: 15))
                        .foregroundStyle(on ? accent.color : WM.f3)
                        .opacity(job.usable ? 1 : 0.35)
                }
                Swatch(code: job.stage, size: 22, radius: 6)
                VStack(alignment: .leading, spacing: 1) {
                    Text("\(job.stage) · \(job.title)")
                        .fontWeight(.semibold).lineLimit(1)
                        .foregroundStyle(job.usable ? Color.primary : WM.f3)
                    jobDetail(job)
                }
                Spacer(minLength: 0)
                if list && job.raid { JobTag(text: "突袭") }
                if job.cleared == true { JobTag(text: "已通") }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
            .background(list && on ? accent.color.opacity(0.09) : Color.clear)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!list || !job.usable || pendingToken != nil)
    }

    private func jobDetail(_ job: CopilotManualJob) -> some View {
        let problem = job.problem ?? ""
        let gaps = job.allGaps
        let text: String
        if !problem.isEmpty {
            text = problem
        } else if !gaps.isEmpty {
            text = "练度不够：\(gaps.joined(separator: "、"))"
        } else {
            text = [job.uploader, job.views.map { "\($0) 次浏览" }].compactMap { $0 }.filter { !$0.isEmpty }
                .joined(separator: " · ")
        }
        return Text(text)
            .font(.system(size: 11.5))
            .foregroundStyle(problem.isEmpty && gaps.isEmpty ? WM.f2 : WM.danger)
            .lineLimit(2)
    }

    // MARK: 汇总

    /// 这次要打的作业：作业集按勾选，单份作业就是那一份。
    private var picked: [CopilotManualJob] {
        guard let option else { return [] }
        if !option.isList { return option.jobs.filter(\.usable) }
        return option.jobs.filter { checked.contains($0.id) && $0.usable }
    }

    /// 每份作业打哪几种难度（和 maa-remote `_manual_entries` 一致）。
    private func fights(_ job: CopilotManualJob) -> String {
        guard option?.isList == true else { return job.modes == ["raid"] ? "突袭" : "当前难度" }
        return job.modes.map { $0 == "raid" ? "突袭" : "普通" }.joined(separator: " + ")
    }

    private var summary: some View {
        let jobs = picked
        let blocker = preview?.blocker ?? ""
        return VStack(alignment: .leading, spacing: 2) {
            FieldLabel(text: "准备开打")
            Text(jobs.isEmpty ? "—" : stagesText(jobs))
                .font(.system(size: jobs.count > 2 ? 18 : 26, weight: .bold)).tracking(-0.5)
                .lineLimit(3)
            if !jobs.isEmpty {
                Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 6) {
                    ForEach(jobs) { job in
                        GridRow {
                            Text(job.stage).foregroundStyle(WM.f3)
                            Text(fights(job))
                        }
                    }
                }
                .font(.system(size: 12)).monospacedDigit()
                .padding(.top, 10)
            }
            if let option {
                FieldLabel(text: "游戏先停在").padding(.top, 14)
                Text(option.screen).font(.system(size: 12.5)).fixedSize(horizontal: false, vertical: true)
            }
            ForEach(preview?.notes ?? [], id: \.self) { note in
                Text(note).font(.system(size: 11.5)).foregroundStyle(WM.f2).padding(.top, 8)
            }
            if !blocker.isEmpty {
                Text(blocker).font(.system(size: 11.5)).foregroundStyle(WM.game).padding(.top, 8)
            }
            if let token = pendingToken {
                Button("取消这次抄作业") { Task { await cancel(token) } }
                    .buttonStyle(WMButtonStyle(kind: .danger))
                    .padding(.top, 12)
            }
            // 不绑回车：和自动模式一样，点了还要过一次确认框。
            GameButton(title: "开打", help: "先确认再开打", big: true, fullWidth: true) {
                GameConfirm(
                    title: "开打 \(stagesText(jobs))？",
                    rows: [
                        ("作业", jobs.map { "\($0.stage) \($0.title)" }.joined(separator: "\n")),
                        ("游戏界面", option?.screen ?? "—"),
                        ("规矩", "不吃理智药、不借助战；界面不对就停"),
                    ],
                    ok: "开打"
                ) { Task { await start() } }
            }
            .disabled(working || jobs.isEmpty || pendingToken != nil || store.readOnly)
            .padding(.top, 14)
        }
        .padding(16)
        .wmCard()
    }

    private func stagesText(_ jobs: [CopilotManualJob]) -> String {
        var seen: Set<String> = []
        return jobs.map(\.stage).filter { seen.insert($0).inserted }.joined(separator: "、")
    }

    private func stagesText(_ option: CopilotManualOption, ids: Set<Int>) -> String {
        let stages = stagesText(option.jobs.filter { ids.contains($0.id) })
        return stages.isEmpty ? "没有能直接打的关" : stages
    }

    // MARK: 动作

    private func parse() {
        let text = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        load("取作业中…", ["copilot", "manual", "parse", text], timeout: 70)
    }

    private func match() {
        load("按本期活动匹配作业中…", ["copilot", "manual", "match"], timeout: 100)
    }

    /// 取作业：新的一次先取消上一次（连带结束子进程），回来的结果对不上就丢掉。
    private func load(_ text: String, _ args: [String], timeout: TimeInterval) {
        let previous = loadTask
        previous?.cancel()
        loadID += 1
        let id = loadID
        loading = text
        preview = nil
        optionKey = nil
        checked = []
        dispatchedToken = nil
        loadTask = Task {
            await previous?.value
            defer { if loadID == id { loading = nil } }
            guard !Task.isCancelled else { return }
            do {
                let receipt = try await RemoteBridge.run(args, timeout: timeout)
                guard loadID == id else { return }
                guard receipt.ok else {
                    message = (false, receipt.message)
                    return
                }
                let loaded = try receipt.decode(CopilotManualPreview.self, snakeCase: false)
                preview = loaded
                if let first = loaded.options.first { pick(first) }
            } catch is CancellationError {
            } catch {
                if loadID == id { message = (false, error.localizedDescription) }
            }
        }
    }

    private func stopLoading() {
        loadTask?.cancel()
        loadTask = nil
        loadID += 1
        loading = nil
    }

    private func pick(_ item: CopilotManualOption) {
        optionKey = item.key
        checked = Set(item.selected)
    }

    private func start() async {
        guard let preview, let option else { return }
        let ids = option.isList ? picked.map { String($0.id) } : []
        working = true
        defer { working = false }
        do {
            let receipt = try await RemoteBridge.run(
                ["copilot", "manual", "start", preview.token, option.key] + ids, timeout: 60)
            message = (receipt.ok, receipt.message)
            if receipt.ok { dispatchedToken = receipt.dictionary["token"] as? String }
        } catch {
            message = (false, error.localizedDescription)
        }
    }

    private func cancel(_ token: String) async {
        working = true
        defer { working = false }
        do {
            let receipt = try await RemoteBridge.run(["copilot", "cancel", token])
            message = (receipt.ok, receipt.message)
            if receipt.ok { dispatchedToken = nil }
        } catch {
            message = (false, error.localizedDescription)
        }
    }
}

/// 作业行尾的小标签（「突袭」「已通」）。
private struct JobTag: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.system(size: 10.5, weight: .semibold))
            .foregroundStyle(WM.f2)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(Capsule().fill(Color.white.opacity(0.08)))
    }
}
