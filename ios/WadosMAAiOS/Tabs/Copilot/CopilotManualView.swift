//
//  CopilotManualView.swift
//  Wado's MAA (iOS)
//
//  手动抄作业：粘贴作业代码（单份或作业集）或匹配本期作业 → 勾要打的 → 开打。
//  不管怎么走到关卡：游戏先停在要求的界面，开打后先核对界面，不对就停。
//

import SwiftUI
import WadosMAAShared

struct CopilotManualView: View {
    @Environment(AppStore.self) private var store

    private enum Phase {
        case idle
        case loading(String)
        case loaded(CopilotManualPreview)
        case failed(String)
    }

    @State private var code = ""
    @State private var phase: Phase = .idle
    @State private var optionKey: String?
    @State private var checked: Set<Int> = []
    @State private var loadTask: Task<Void, Never>?
    @State private var isConfirming = false
    @State private var isLaunching = false
    @FocusState private var isCodeFocused: Bool

    private var preview: CopilotManualPreview? {
        if case let .loaded(preview) = phase { return preview }
        return nil
    }

    private var option: CopilotManualOption? {
        preview?.options.first { $0.key == optionKey } ?? preview?.options.first
    }

    /// 这次要打的作业：作业集按勾选，单份作业就是那一份。
    private var picked: [CopilotManualJob] {
        guard let option else { return [] }
        if !option.isList { return option.jobs.filter(\.usable) }
        return option.jobs.filter { checked.contains($0.id) && $0.usable }
    }

    var body: some View {
        List {
            Section { input }
                .listRowBackground(rowBackground)
            switch phase {
            case .idle:
                EmptyView()
            case let .loading(text):
                Section { loadingRow(text) }
                    .listRowBackground(rowBackground)
            case let .failed(message):
                Section {
                    Text(message).scaledFont(size: 15).foregroundStyle(Palette.red)
                }
                .listRowBackground(rowBackground)
            case let .loaded(preview):
                loaded(preview)
            }
        }
        .scrollContentBackground(.hidden)
        .background(Palette.background)
        .scrollDismissesKeyboard(.interactively)
        .dimmedWhenDisconnected()
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if option != nil { launchBar }
        }
        .onDisappear { loadTask?.cancel() }
    }

    private var rowBackground: Color {
        store.isDisconnected ? Palette.card.opacity(0.5) : Palette.card
    }

    // MARK: - 输入

    @ViewBuilder private var input: some View {
        HStack(spacing: 10) {
            TextField("作业代码", text: $code)
                .focused($isCodeFocused)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .submitLabel(.search)
                .onSubmit { parse() }
                .frame(minHeight: 44)
            PasteButton(payloadType: String.self) { strings in
                Task { @MainActor in
                    code = (strings.first ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    parse()
                }
            }
            .labelStyle(.iconOnly)
            .buttonBorderShape(.capsule)
        }
        Button("匹配本期作业", systemImage: "sparkle.magnifyingglass") { match() }
            .frame(minHeight: 44)
            .disabled(!store.canWrite || isLoading)
    }

    private var isLoading: Bool {
        if case .loading = phase { return true }
        return false
    }

    private func loadingRow(_ text: String) -> some View {
        HStack(spacing: 12) {
            ProgressView()
            Text(text).scaledFont(size: 16)
            Spacer(minLength: 8)
            Button("取消") {
                loadTask?.cancel()
                phase = .idle
            }
        }
        .frame(minHeight: 44)
    }

    // MARK: - 结果

    @ViewBuilder private func loaded(_ preview: CopilotManualPreview) -> some View {
        if preview.options.count > 1 {
            Section("作业集") {
                ForEach(preview.options) { optionRow($0) }
            }
            .listRowBackground(rowBackground)
        }
        if let option {
            Section(option.title) {
                ForEach(option.jobs) { jobRow($0, list: option.isList) }
            }
            .listRowBackground(rowBackground)
            Section {
                VStack(alignment: .leading, spacing: 4) {
                    Text("游戏先停在").scaledFont(size: 14, weight: .semibold).foregroundStyle(Palette.secondary)
                    Text(option.screen).scaledFont(size: 16, weight: .semibold)
                }
                .padding(.vertical, 4)
                if !option.isList, option.jobs.first?.modes == ["normal", "raid"] {
                    Text("也适配突袭：打完切到突袭难度的详情页再开一次")
                        .scaledFont(size: 15).foregroundStyle(Palette.secondary)
                }
                ForEach(preview.notes ?? [], id: \.self) { note in
                    Text(note).scaledFont(size: 15).foregroundStyle(Palette.secondary)
                }
                if let blocker = preview.blocker, !blocker.isEmpty {
                    Text(blocker).scaledFont(size: 15, weight: .semibold).foregroundStyle(Palette.amber)
                }
            }
            .listRowBackground(rowBackground)
        }
    }

    private func optionRow(_ item: CopilotManualOption) -> some View {
        Button {
            pick(item)
        } label: {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.title).scaledFont(size: 16, weight: .bold).lineLimit(2)
                    Text(stagesText(item.jobs.filter { item.selected.contains($0.id) }, empty: "没有能直接打的关"))
                        .scaledFont(size: 14).foregroundStyle(Palette.secondary).lineLimit(1)
                }
                Spacer(minLength: 8)
                if item.key == option?.key {
                    Image(systemName: "checkmark").scaledFont(size: 15, weight: .bold).foregroundStyle(Palette.accent)
                }
            }
            .frame(minHeight: 50)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(item.key == option?.key ? .isSelected : [])
    }

    private func jobRow(_ job: CopilotManualJob, list: Bool) -> some View {
        let isOn = checked.contains(job.id)
        return Button {
            guard list, job.usable else { return }
            if isOn { checked.remove(job.id) } else { checked.insert(job.id) }
        } label: {
            HStack(spacing: 12) {
                if list { checkbox(isOn: isOn, usable: job.usable) }
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(job.stage).scaledFont(size: 16, weight: .bold)
                        if list && job.raid { tag("突袭", color: Palette.blue) }
                        if job.cleared == true { tag("已通", color: Palette.green) }
                    }
                    Text(job.title).scaledFont(size: 15).lineLimit(1)
                        .foregroundStyle(job.usable ? Color.primary : Palette.secondary)
                    detail(job)
                }
                Spacer(minLength: 0)
            }
            .frame(minHeight: 58)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .disabled(!list || !job.usable)
        .accessibilityAddTraits(isOn ? .isSelected : [])
    }

    @ViewBuilder private func detail(_ job: CopilotManualJob) -> some View {
        let problem = job.problem ?? ""
        if !problem.isEmpty {
            Text(problem).scaledFont(size: 14).foregroundStyle(Palette.red)
        } else if !job.allGaps.isEmpty {
            Text("缺 " + job.allGaps.joined(separator: "　")).scaledFont(size: 14).foregroundStyle(Palette.red)
                .lineLimit(2)
        }
    }

    private func checkbox(isOn: Bool, usable: Bool) -> some View {
        ZStack {
            if isOn {
                Circle().fill(Palette.accent)
                Image(systemName: "checkmark").scaledFont(size: 12, weight: .heavy).foregroundStyle(.white)
            } else {
                Circle().strokeBorder(usable ? Palette.secondary : Palette.red, lineWidth: 2)
            }
        }
        .frame(width: 24, height: 24)
        .opacity(usable ? 1 : 0.5)
    }

    private func tag(_ text: String, color: Color) -> some View {
        Text(text)
            .scaledFont(size: 12, weight: .bold)
            .foregroundStyle(color)
            .padding(.horizontal, 6)
            .padding(.vertical, 1)
            .background(color.opacity(0.14), in: .capsule)
    }

    // MARK: - 开打

    private var launchBar: some View {
        let jobs = picked
        let canLaunch = !jobs.isEmpty && store.canWrite && store.activeRun == nil && !isLaunching
        let title = store.activeRun.map { "\($0.title)运行中" } ?? (jobs.isEmpty ? "先勾要打的关" : "开打 \(stagesText(jobs, empty: ""))")
        return Button {
            isConfirming = true
        } label: {
            Group {
                if isLaunching {
                    ProgressView().tint(.white)
                } else {
                    Text(title).lineLimit(1).minimumScaleFactor(0.7)
                }
            }
            .scaledFont(size: 18, weight: .bold)
            .foregroundStyle(canLaunch ? Color.white : Palette.secondary)
            .frame(maxWidth: .infinity, minHeight: 58)
            .padding(.horizontal, 12)
            .background(canLaunch ? Palette.accent : Palette.ghost, in: .capsule)
        }
        .buttonStyle(.plain)
        .disabled(!canLaunch)
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .alert("开打 \(stagesText(jobs, empty: ""))？", isPresented: $isConfirming) {
            Button("开打") { launch(jobs) }
            Button("取消", role: .cancel) {}
        } message: {
            Text("游戏先停在\(option?.screen ?? "")。不吃理智药、不借助战，界面不对就停。")
        }
    }

    private func stagesText(_ jobs: [CopilotManualJob], empty: String) -> String {
        var seen: Set<String> = []
        let stages = jobs.map(\.stage).filter { seen.insert($0).inserted }
        return stages.isEmpty ? empty : stages.joined(separator: "、")
    }

    // MARK: - 动作

    private func parse() {
        let text = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, store.canWrite else { return }
        isCodeFocused = false
        load("正在取作业", code: text)
    }

    private func match() {
        isCodeFocused = false
        load("正在匹配本期作业", code: nil)
    }

    private func load(_ text: String, code: String?) {
        loadTask?.cancel()
        phase = .loading(text)
        optionKey = nil
        checked = []
        loadTask = Task {
            let outcome = await store.loadManualCopilot(code: code)
            guard !Task.isCancelled else { return }
            switch outcome {
            case let .loaded(preview):
                phase = .loaded(preview)
                if let first = preview.options.first { pick(first) }
            case let .failed(message):
                phase = .failed(message)
            case .canceled:
                phase = .idle
            }
        }
    }

    private func pick(_ item: CopilotManualOption) {
        optionKey = item.key
        checked = Set(item.selected)
    }

    private func launch(_ jobs: [CopilotManualJob]) {
        guard let preview, let option else { return }
        isLaunching = true
        Task {
            let ok = await store.startManualCopilot(
                token: preview.token, option: option.key, jobIDs: option.isList ? jobs.map(\.id) : [])
            isLaunching = false
            guard ok else { return }
            phase = .idle
            code = ""
            if store.activeRun != nil {
                store.isRunSheetPresented = true
            } else {
                store.showToast(AppToast(text: "已开打 \(stagesText(jobs, empty: ""))", actionTitle: "查看", action: .showRun))
            }
        }
    }
}
