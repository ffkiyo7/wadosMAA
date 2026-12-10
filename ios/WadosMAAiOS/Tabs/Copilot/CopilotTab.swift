//
//  CopilotTab.swift
//  Wado's MAA (iOS)
//
//  抄作业（v5 原型）：仅支持当期活动匹配与单关候选。
//  无活动开放时只提示不展示内容；有活动时展示活动头、分区胶囊、四列关卡矩阵与手风琴作业卡。
//

import SwiftUI
import WadosMAAShared

struct CopilotTab: View {
    @Environment(AppStore.self) private var store

    private enum MatchPhase: Equatable {
        case idle
        case loading
        case loaded
        case noActivity
        case failed(String)
    }

    private enum StagePhase: Equatable {
        case idle
        case loading
        case loaded
        case failed(String)
    }

    private struct PendingLaunch: Identifiable {
        let id = UUID()
        let token: String
        let option: String
        let jobIDs: [Int]
        let stageTitle: String
    }

    @State private var matchPhase: MatchPhase = .idle
    @State private var stagePhase: StagePhase = .idle
    @State private var selectedAreaKey: String?
    @State private var selectedStage: String?
    @State private var expandedSetKey: String?
    @State private var expandedStageJobID: Int?
    @State private var refreshRotation: Double = 0
    @State private var isRefreshing = false
    @State private var isLaunching = false
    @State private var isBlockerPopoverPresented = false
    @State private var pendingLaunch: PendingLaunch?
    @State private var matchTask: Task<Void, Never>?
    @State private var stageTask: Task<Void, Never>?

    private var activity: RunChoices.Activity? {
        store.choices?.activity
    }

    private var hasOpenActivity: Bool {
        activity != nil && matchPhase != .noActivity
    }

    private var areas: [CopilotManualArea] {
        if let areas = store.copilotMatch?.areas, !areas.isEmpty {
            return areas
        }
        return fallbackAreas
    }

    private var currentArea: CopilotManualArea? {
        if let key = selectedAreaKey, let found = areas.first(where: { $0.key == key }) {
            return found
        }
        return areas.first(where: { $0.todo > 0 }) ?? areas.first
    }

    private var areaOptions: [CopilotManualOption] {
        guard let match = store.copilotMatch, let area = currentArea else { return [] }
        if !area.options.isEmpty {
            let byKey = Dictionary(uniqueKeysWithValues: match.options.map { ($0.key, $0) })
            return area.options.compactMap { byKey[$0] }
        }
        return match.options.filter { $0.area == area.key }
    }

    private var currentStagePreview: CopilotManualStagePreview? {
        selectedStage.flatMap { store.copilotStageCache[$0] }
    }

    private var activeBlocker: String? {
        let raw = selectedStage == nil ? store.copilotMatch?.blocker : currentStagePreview?.blocker
        let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? nil : trimmed
    }

    var body: some View {
        NavigationStack {
            Group {
                if !store.hasData || store.choices == nil {
                    skeletonContent
                } else if let activity, hasOpenActivity {
                    activityContent(activity)
                } else {
                    noActivityContent
                }
            }
            .background(Palette.background)
            .toolbar(.hidden, for: .navigationBar)
            .navigationTitle("抄作业")
        }
        .task(id: activity?.name) {
            guard activity != nil else {
                selectedStage = nil
                selectedAreaKey = nil
                matchPhase = .idle
                return
            }
            if store.copilotMatch != nil {
                syncDefaultAreaAndCard()
                matchPhase = .loaded
            }
            await loadMatch(refresh: false)
        }
        .onChange(of: store.activeRun == nil) { wasIdle, isNowIdle in
            // 抄作业刚跑完时轻刷一次（命中后端缓存但重算最新通关态）。
            if !wasIdle, isNowIdle, activity != nil, store.selectedTab == .copilot {
                Task { await loadMatch(refresh: false) }
            }
        }
        .onChange(of: activeBlocker == nil) { _, cleared in
            if cleared { isBlockerPopoverPresented = false }
        }
        .onDisappear {
            matchTask?.cancel()
            stageTask?.cancel()
            isRefreshing = false
        }
    }

    // MARK: - 加载骨架 & 无活动态

    private var skeletonContent: some View {
        ScrollView {
            VStack(spacing: 12) {
                ConnectionBanner()
                SkeletonBlock(height: 68, isAnimated: !store.isDisconnected)
                SkeletonBlock(height: 112, isAnimated: !store.isDisconnected)
                SkeletonBlock(height: 136, isAnimated: !store.isDisconnected)
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .padding(.bottom, 24)
        }
        .refreshable { await store.refreshSnapshot() }
    }

    private var noActivityContent: some View {
        ScrollView {
            VStack(spacing: 12) {
                ConnectionBanner()
                ContentUnavailableView {
                    Label("当前没有开放的活动", systemImage: "square.on.square")
                } description: {
                    Text("游戏内开启活动后，可在此匹配当期作业")
                }
                .frame(minHeight: 440)
                .dimmedWhenDisconnected()
            }
            .padding(.horizontal, 16)
            .padding(.top, 4)
            .padding(.bottom, 24)
        }
        .refreshable {
            matchPhase = .idle
            await store.refreshSnapshot()
        }
    }

    // MARK: - 活动主界面（v5 原型）

    private func activityContent(_ activity: RunChoices.Activity) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if store.showsConnectionBanner {
                ConnectionBanner()
                    .padding(.horizontal, 16)
                    .padding(.top, 4)
            }
            activityHeader(activity)
            if !areas.isEmpty {
                chipBar
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if let area = currentArea, !area.stages.isEmpty {
                        stageGridCard(area)
                    }
                    if let stage = selectedStage {
                        singleStageList(stage)
                    } else {
                        setList
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 2)
                .padding(.bottom, 28)
            }
            .refreshable { await loadMatch(refresh: true) }
        }
        .dimmedWhenDisconnected()
        .alert(
            pendingLaunch.map { "开始打 \($0.stageTitle)？" } ?? "",
            isPresented: Binding(
                get: { pendingLaunch != nil },
                set: { if !$0 { pendingLaunch = nil } }),
            presenting: pendingLaunch
        ) { launch in
            Button("取消", role: .cancel) {}
            Button("开始行动") { executeLaunch(launch) }
                .keyboardShortcut(.defaultAction)
        } message: { _ in
            Text("⚠️ 请先将游戏切到活动页面再开始")
        }
    }

    private func activityHeader(_ activity: RunChoices.Activity) -> some View {
        let meta = CopilotFormat.activityMeta(activity)
        return HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                Text(activity.name)
                    .scaledFont(size: 28, weight: .heavy)
                    .tracking(-0.4)
                    .lineLimit(1)
                    .truncationMode(.tail)
                if !meta.range.isEmpty || meta.remaining != nil {
                    metaText(meta)
                        .scaledFont(size: 13)
                        .lineLimit(1)
                        .minimumScaleFactor(0.85)
                }
            }
            Spacer(minLength: 4)
            if let blocker = activeBlocker {
                blockerButton(blocker)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 8)
        .padding(.bottom, 10)
    }

    private func blockerButton(_ blocker: String) -> some View {
        Button {
            isBlockerPopoverPresented = true
        } label: {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 19, weight: .semibold))
                .foregroundStyle(Palette.orange)
                .frame(width: 34, height: 34)
                .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("当前无法开打提醒")
        .accessibilityHint(blocker)
        .popover(isPresented: $isBlockerPopoverPresented, arrowEdge: .top) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 6) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(Palette.orange)
                    Text("暂不可开打")
                        .scaledFont(size: 14, weight: .bold)
                        .foregroundStyle(Color.primary)
                }
                Text(blocker)
                    .scaledFont(size: 13)
                    .foregroundStyle(Palette.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Button {
                    isBlockerPopoverPresented = false
                    Task { await recheckBlocker() }
                } label: {
                    Text("重新检查")
                        .scaledFont(size: 13, weight: .semibold)
                        .foregroundStyle(Palette.accent)
                }
                .buttonStyle(.plain)
                .disabled(!store.canWrite || isRefreshing)
            }
            .padding(14)
            .frame(width: 256, alignment: .leading)
            .presentationCompactAdaptation(.popover)
        }
    }

    private func metaText(_ meta: (range: String, remaining: String?, isUrgent: Bool)) -> Text {
        switch (meta.range.isEmpty, meta.remaining) {
        case (false, let remaining?):
            let lead = Text("\(meta.range) · ").foregroundStyle(Palette.secondary)
            let tail = Text(remaining)
                .fontWeight(meta.isUrgent ? .semibold : .regular)
                .foregroundStyle(meta.isUrgent ? Palette.orange : Palette.secondary)
            return Text("\(lead)\(tail)")
        case (false, nil):
            return Text(meta.range).foregroundStyle(Palette.secondary)
        case (true, let remaining?):
            return Text(remaining)
                .fontWeight(meta.isUrgent ? .semibold : .regular)
                .foregroundStyle(meta.isUrgent ? Palette.orange : Palette.secondary)
        case (true, nil):
            return Text("")
        }
    }

    // MARK: - 分区胶囊 + 右侧复用位（刷新 ↔ 清除）

    private var chipBar: some View {
        HStack(spacing: 7) {
            ForEach(areas) { area in
                areaChip(area, isSelected: currentArea?.key == area.key)
            }
            Spacer(minLength: 4)
            barActionSlot
        }
        .padding(.horizontal, 16)
        .padding(.top, 2)
        .padding(.bottom, 10)
    }

    private func areaChip(_ area: CopilotManualArea, isSelected: Bool) -> some View {
        Button {
            withAnimation(.snappy) {
                selectedAreaKey = area.key
                selectedStage = nil
                stagePhase = .idle
                expandedSetKey = nil
            }
            syncDefaultExpandedSet()
        } label: {
            HStack(spacing: 5) {
                Text(area.title)
                    .foregroundStyle(isSelected ? Palette.accent : Color.primary)
                Text("\(area.done)/\(area.total)")
                    .monospacedDigit()
                    .foregroundStyle(isSelected ? Palette.accent.opacity(0.78) : Palette.secondary)
            }
            .scaledFont(size: 13, weight: .semibold)
            .padding(.horizontal, 12)
            .frame(height: 34)
            .background(isSelected ? Palette.accentSoft : Palette.card, in: .capsule)
            .overlay {
                Capsule().strokeBorder(isSelected ? Palette.accent : .clear, lineWidth: 1.5)
            }
            .contentShape(.capsule)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(area.title) \(area.done)/\(area.total)")
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }

    @ViewBuilder private var barActionSlot: some View {
        if selectedStage != nil {
            Button {
                withAnimation(.snappy) {
                    selectedStage = nil
                    stagePhase = .idle
                }
            } label: {
                Text("清除")
                    .scaledFont(size: 13, weight: .semibold)
                    .foregroundStyle(Palette.accent)
                    .padding(.horizontal, 6)
                    .frame(minHeight: 34)
                    .contentShape(.rect)
            }
            .buttonStyle(.plain)
        } else {
            Button {
                withAnimation(.easeInOut(duration: 0.55)) {
                    refreshRotation += 360
                }
                Task { await loadMatch(refresh: true) }
            } label: {
                Image(systemName: "arrow.clockwise")
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(Palette.secondary)
                    .rotationEffect(.degrees(refreshRotation))
                    .frame(width: 34, height: 34)
                    .contentShape(.circle)
            }
            .buttonStyle(.plain)
            .disabled(!store.canWrite || isRefreshing)
            .opacity(store.canWrite ? 1 : 0.45)
            .accessibilityLabel("刷新当期作业")
        }
    }

    // MARK: - 四列关卡矩阵（v5 .wcard-grid）

    private func stageGridCard(_ area: CopilotManualArea) -> some View {
        let columns = Array(repeating: GridItem(.flexible(), spacing: 6), count: 4)
        return LazyVGrid(columns: columns, spacing: 6) {
            ForEach(area.stages) { stage in
                stageCell(stage)
            }
        }
        .padding(10)
        .background(Palette.card, in: .rect(cornerRadius: 22, style: .continuous))
    }

    private func stageCell(_ stage: CopilotManualAreaStage) -> some View {
        let isSelected = selectedStage == stage.stage
        let background: Color =
            if isSelected { Palette.accentSoft }
            else if stage.lastFailed { Palette.orangeSoft }
            else { Palette.cellBackground }
        let foreground: Color =
            if isSelected { Palette.accent }
            else if stage.lastFailed { Palette.orange }
            else if stage.isFullCleared { Palette.secondary }
            else { Color.primary }
        let shortCode = CopilotFormat.shortStageCode(stage.stage)

        return Button {
            selectStage(stage.stage)
        } label: {
            HStack(spacing: 4) {
                StageHexIcon(state: StageClearBadgeState(clearState: stage.clearState))
                Text(shortCode)
                    .scaledFont(size: 13, weight: .semibold)
                    .monospacedDigit()
                    .lineLimit(1)
                    .minimumScaleFactor(0.72)
            }
            .foregroundStyle(foreground)
            .padding(.horizontal, 4)
            .frame(maxWidth: .infinity)
            .frame(height: 38)
            .background(background, in: .rect(cornerRadius: 11, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 11, style: .continuous)
                    .strokeBorder(isSelected ? Palette.accent : .clear, lineWidth: 1.5)
            }
            .contentShape(.rect(cornerRadius: 11, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(stageAccessibilityLabel(shortCode, stage))
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }

    private func stageAccessibilityLabel(_ shortCode: String, _ stage: CopilotManualAreaStage) -> String {
        let state =
            if stage.isFullCleared { "已全通" }
            else if stage.isNormalCleared { "普通已通，突袭待补" }
            else { "未通" }
        return stage.lastFailed ? "\(shortCode)，\(state)，上次失败" : "\(shortCode)，\(state)"
    }

    // MARK: - 作业集列表（默认模式）

    @ViewBuilder private var setList: some View {
        if case .loading = matchPhase, store.copilotMatch == nil {
            SkeletonBlock(height: 116, isAnimated: !store.isDisconnected)
            SkeletonBlock(height: 98, isAnimated: !store.isDisconnected)
        } else if case let .failed(message) = matchPhase, store.copilotMatch == nil {
            retryCard(message: message, buttonTitle: "重新匹配") {
                Task { await loadMatch(refresh: true) }
            }
        } else if let match = store.copilotMatch {
            if !areaOptions.isEmpty {
                VStack(spacing: 10) {
                    ForEach(areaOptions) { option in
                        setCard(option, token: match.token)
                    }
                }
            } else if currentArea?.todo == 0 {
                statusCard("本区关卡已全部通关")
            } else {
                statusCard("暂无覆盖本区的作业集，可点击上方关卡查看单关作业")
            }
        }
    }

    private func setCard(_ option: CopilotManualOption, token: String) -> some View {
        let selectedSet = Set(option.selected)
        let targetStages = option.jobs.filter { selectedSet.contains($0.id) }.map(\.stage)
        let stageTitle = CopilotFormat.stageRangeTitle(targetStages)
        let cardTitle = CopilotFormat.structuredSetTitle(for: option)
        let operators = CopilotFormat.mergedOperators(for: option)
        let author = option.set?.creator ?? ""
        let runnable = !option.selected.isEmpty && canLaunch

        return CopilotJobCard(
            title: cardTitle,
            author: author,
            operators: operators,
            isUsable: true,
            isCleared: option.selected.isEmpty,
            isExpanded: expandedSetKey == option.key,
            ctaTitle: ctaTitle,
            ctaEnabled: runnable,
            isLaunching: isLaunching,
            fallbackReason: nil,
            onToggle: {
                withAnimation(.snappy) {
                    expandedSetKey = expandedSetKey == option.key ? nil : option.key
                }
            },
            onLaunch: {
                pendingLaunch = PendingLaunch(
                    token: token, option: option.key, jobIDs: option.selected,
                    stageTitle: stageTitle.isEmpty ? cardTitle : stageTitle)
            })
    }

    // MARK: - 单关作业列表（选中关卡模式）

    @ViewBuilder private func singleStageList(_ stage: String) -> some View {
        if case .loading = stagePhase, currentStagePreview == nil {
            SkeletonBlock(height: 112, isAnimated: !store.isDisconnected)
            SkeletonBlock(height: 96, isAnimated: !store.isDisconnected)
        } else if case let .failed(message) = stagePhase, currentStagePreview == nil {
            retryCard(message: message, buttonTitle: "重试") {
                loadStage(stage)
            }
        } else if let preview = currentStagePreview {
            if preview.jobs.isEmpty {
                statusCard("\(CopilotFormat.shortStageCode(stage)) 暂时没有可用作业")
            } else {
                VStack(spacing: 10) {
                    ForEach(preview.jobs) { job in
                        singleJobCard(job, preview: preview)
                    }
                }
            }
        }
    }

    private func singleJobCard(_ job: CopilotManualJob, preview: CopilotManualStagePreview) -> some View {
        let isUsable = job.perfect && job.usable
        let isCleared = job.cleared == true
        let operators = CopilotFormat.sortedOperators(job.operatorList)
        let fallbackReason =
            job.problem?.isEmpty == false ? job.problem : job.allGaps.joined(separator: "、")

        return CopilotJobCard(
            title: CopilotFormat.structuredJobTitle(for: job, fallbackStage: preview.stage),
            author: job.uploader ?? "",
            operators: operators,
            isUsable: isUsable,
            isCleared: isCleared,
            isExpanded: expandedStageJobID == job.id,
            ctaTitle: ctaTitle,
            ctaEnabled: job.isRunnable && canLaunch,
            isLaunching: isLaunching,
            fallbackReason: fallbackReason,
            onToggle: {
                withAnimation(.snappy) {
                    expandedStageJobID = expandedStageJobID == job.id ? nil : job.id
                }
            },
            onLaunch: {
                pendingLaunch = PendingLaunch(
                    token: preview.token, option: preview.option, jobIDs: [job.id],
                    stageTitle: CopilotFormat.shortStageCode(preview.stage))
            })
    }

    // MARK: - 提示卡片

    private func statusCard(_ text: String) -> some View {
        Text(text)
            .scaledFont(size: 13, weight: .regular)
            .foregroundStyle(Palette.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 15)
            .padding(.vertical, 16)
            .background(Palette.card, in: .rect(cornerRadius: 22, style: .continuous))
    }

    private func retryCard(message: String, buttonTitle: String, action: @escaping () -> Void) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(message)
                .scaledFont(size: 13, weight: .regular)
                .foregroundStyle(Palette.red)
            Button(action: action) {
                Text(buttonTitle)
                    .scaledFont(size: 15.5, weight: .bold)
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .frame(height: 44)
                    .background(Palette.accent, in: .capsule)
            }
            .buttonStyle(.plain)
            .disabled(!store.canWrite)
        }
        .padding(15)
        .background(Palette.card, in: .rect(cornerRadius: 22, style: .continuous))
    }

    // MARK: - 开打与数据加载

    private var canLaunch: Bool {
        store.canWrite && store.activeRun == nil && !isLaunching
    }

    private var ctaTitle: String {
        if let run = store.activeRun { return "\(run.title)运行中" }
        return "开始行动"
    }

    private func recheckBlocker() async {
        if let stage = selectedStage {
            loadStage(stage)
        }
        await loadMatch(refresh: false)
    }

    private func loadMatch(refresh: Bool) async {
        matchTask?.cancel()
        if store.copilotMatch == nil {
            matchPhase = .loading
        }
        if refresh { isRefreshing = true }
        let task = Task {
            let outcome = await store.matchCurrentCopilot(refresh: refresh)
            guard !Task.isCancelled else { return }
            isRefreshing = false
            switch outcome {
            case .loaded:
                matchPhase = .loaded
                syncDefaultAreaAndCard()
            case .noActivity:
                matchPhase = .noActivity
                selectedStage = nil
            case let .failed(message):
                if store.copilotMatch != nil {
                    store.showToast(AppToast(text: message))
                    matchPhase = .loaded
                } else {
                    matchPhase = .failed(message)
                }
            case .canceled:
                if store.copilotMatch == nil { matchPhase = .idle }
            }
        }
        matchTask = task
        await task.value
    }

    private func selectStage(_ stage: String) {
        if selectedStage == stage {
            withAnimation(.snappy) {
                selectedStage = nil
                stagePhase = .idle
            }
            return
        }
        withAnimation(.snappy) {
            selectedStage = stage
            expandedStageJobID = nil
        }
        if let cached = store.copilotStageCache[stage] {
            stagePhase = .loaded
            expandedStageJobID = defaultStageJobID(for: cached)
            return
        }
        loadStage(stage)
    }

    private func loadStage(_ stage: String) {
        stageTask?.cancel()
        stagePhase = .loading
        stageTask = Task {
            let outcome = await store.loadStageCopilots(stage: stage)
            guard !Task.isCancelled, selectedStage == stage else { return }
            switch outcome {
            case let .loaded(preview):
                stagePhase = .loaded
                expandedStageJobID = defaultStageJobID(for: preview)
            case let .failed(message):
                stagePhase = .failed(message)
            case .canceled:
                stagePhase = .idle
            }
        }
    }

    private func executeLaunch(_ launch: PendingLaunch) {
        isLaunching = true
        Task {
            let ok = await store.startManualCopilot(
                token: launch.token, option: launch.option, jobIDs: launch.jobIDs)
            isLaunching = false
            guard ok else { return }
            if store.activeRun != nil {
                store.isRunSheetPresented = true
            } else {
                store.showToast(AppToast(text: "已开始打 \(launch.stageTitle)", actionTitle: "查看", action: .showRun))
            }
        }
    }

    private func syncDefaultAreaAndCard() {
        if let key = selectedAreaKey, areas.contains(where: { $0.key == key }) {
            // 保留用户当前选中的区
        } else {
            selectedAreaKey = areas.first(where: { $0.todo > 0 })?.key ?? areas.first?.key
        }
        syncDefaultExpandedSet()
    }

    private func syncDefaultExpandedSet() {
        if let current = expandedSetKey, areaOptions.contains(where: { $0.key == current }) {
            return
        }
        expandedSetKey = areaOptions.first?.key
    }

    private func defaultStageJobID(for preview: CopilotManualStagePreview) -> Int? {
        preview.jobs.first(where: \.isRunnable)?.id ?? preview.jobs.first?.id
    }

    // MARK: - 兼容旧版后端（无 areas 字段时按 copilotStages 组装网格）

    private var fallbackAreas: [CopilotManualArea] {
        guard let rows = store.copilotStages?.stages, !rows.isEmpty else { return [] }
        let defs = [("normal", "普通"), ("ex", "EX"), ("s", "S")]
        return defs.compactMap { key, title in
            let group = rows.filter { $0.stageCategory == key }
            guard !group.isEmpty else { return nil }
            let jsonStages: [[String: Any]] = group.map { row in
                let clearState =
                    row.status == "cleared" ? "full"
                    : row.status == "raid_pending" ? "normal" : "none"
                return [
                    "stage": row.stage,
                    "clear_state": clearState,
                    "last_failed": false,
                    "pending": clearState == "full" ? [] : (clearState == "normal" ? ["raid"] : ["normal"]),
                ]
            }
            let done = group.filter { $0.status == "cleared" }.count
            let options = (store.copilotMatch?.options ?? [])
                .filter { $0.area == key }
                .map(\.key)
            let payload: [String: Any] = [
                "key": key, "title": title, "done": done, "todo": group.count - done,
                "total": group.count, "options": options, "stages": jsonStages,
            ]
            guard let data = try? JSONSerialization.data(withJSONObject: payload) else { return nil }
            return try? JSONDecoder().decode(CopilotManualArea.self, from: data)
        }
    }
}
