//
//  CopilotJobCard.swift
//  Wado's MAA (iOS)
//
//  作业集 / 单关作业卡片（v5 .jcard：手风琴展开、干员头像行、开始行动按钮、不可用原因）
//  及活动时间与关卡范围格式化工具。
//

import SwiftUI
import WadosMAAShared

// MARK: - 格式化与数据聚合

enum CopilotFormat {
    private static var calendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = BeijingTime.zone
        return calendar
    }

    /// 活动时间行：`12-02 16:00 – 12-16 04:00` + `剩 6 天`；最后 1–2 天（≤ 48 小时）标急。
    static func activityMeta(
        _ activity: RunChoices.Activity, now: Date = Date()
    ) -> (range: String, remaining: String?, isUrgent: Bool) {
        let startText = activity.start.map(shortStamp)
        let endText = activity.end.map(shortStamp)
        let range: String
        if let startText, let endText {
            range = "\(startText) – \(endText)"
        } else if let endText {
            range = "截止 \(endText)"
        } else {
            range = ""
        }
        guard let end = activity.end else { return (range, nil, false) }
        let seconds = end.timeIntervalSince(now)
        let remaining = BeijingDay.remaining(until: end, now: now)
        let isUrgent = seconds > 0 && seconds <= 48 * 3600
        return (range, remaining, isUrgent)
    }

    private static func shortStamp(_ date: Date) -> String {
        let parts = calendar.dateComponents([.month, .day, .hour, .minute], from: date)
        return String(
            format: "%02d-%02d %02d:%02d",
            parts.month ?? 0, parts.day ?? 0, parts.hour ?? 0, parts.minute ?? 0)
    }

    /// 网格与弹窗用短关名：`DS-EX-1` → `EX-1`、`DS-S-2` → `S-2`、`DS-1` → `DS-1`。
    static func shortStageCode(_ stage: String) -> String {
        let parts = stage.split(separator: "-")
        if parts.count == 3, ["EX", "S"].contains(parts[1].uppercased()) {
            return "\(parts[1].uppercased())-\(parts[2])"
        }
        return stage
    }

    /// 结构化作业集标题：`DS-EX-1~EX-8（含突袭）`、`DS-1~DS-8`、`DS-EX-2（仅突袭）`。
    static func structuredSetTitle(for option: CopilotManualOption) -> String {
        let selectedSet = Set(option.selected)
        let targetJobs = option.jobs.filter { selectedSet.contains($0.id) }
        let source = targetJobs.isEmpty ? option.jobs : targetJobs
        let stages = source.map(\.stage)
        let modes = source.flatMap { job in
            if let runs = job.runs, !runs.isEmpty { return runs }
            return job.modes
        }
        let structured = structuredStageTitle(stages: stages, modes: modes)
        return structured.isEmpty ? option.title : structured
    }

    /// 结构化单关作业标题：`DS-EX-3（含突袭）`、`DS-EX-2（仅突袭）`、`DS-1`。
    static func structuredJobTitle(for job: CopilotManualJob, fallbackStage: String) -> String {
        let stage = job.stage.isEmpty ? fallbackStage : job.stage
        let modes =
            if job.cleared != true, let runs = job.runs, !runs.isEmpty { runs }
            else { job.modes }
        let structured = structuredStageTitle(stages: [stage], modes: modes)
        return structured.isEmpty ? job.title : structured
    }

    static func structuredStageTitle(stages: [String], modes: [String]) -> String {
        var seen: Set<String> = []
        let unique = stages.filter { !$0.isEmpty && seen.insert($0).inserted }
        guard let first = unique.first else { return "" }
        let base: String
        if unique.count == 1 {
            base = first
        } else if isConsecutive(unique), let last = unique.last {
            base = "\(first)~\(shortStageCode(last))"
        } else if unique.count == 2 {
            base = "\(first)、\(shortStageCode(unique[1]))"
        } else {
            base = "\(first) 等 \(unique.count) 关"
        }
        let hasNormal = modes.contains("normal")
        let hasRaid = modes.contains("raid")
        let suffix =
            if hasNormal && hasRaid { "（含突袭）" }
            else if hasRaid { "（仅突袭）" }
            else { "" }
        return base + suffix
    }

    /// 连续关卡合并成 `EX-2 ~ EX-8`，否则用「、」拼接；单关直接返回短名 `EX-3`。
    static func stageRangeTitle(_ stages: [String]) -> String {
        var seen: Set<String> = []
        let unique = stages.filter { seen.insert($0).inserted }
        let short = unique.map(shortStageCode)
        guard short.count >= 2 else { return short.first ?? "" }
        if isConsecutive(short), let first = short.first, let last = short.last {
            return "\(first) ~ \(last)"
        }
        return short.joined(separator: "、")
    }

    private static func isConsecutive(_ codes: [String]) -> Bool {
        var prefix: String?
        var previous: Int?
        for code in codes {
            guard let dash = code.lastIndex(of: "-"),
                let number = Int(code[code.index(after: dash)...])
            else { return false }
            let head = String(code[..<dash])
            if let prefix, prefix != head { return false }
            if let previous, number != previous + 1 { return false }
            prefix = head
            previous = number
        }
        return true
    }

    /// 按状态优先级排序：未拥有 → 练度不足 → 满足，同状态保原序。
    static func sortedOperators(_ operators: [CopilotOperator]) -> [CopilotOperator] {
        var missing: [CopilotOperator] = []
        var gap: [CopilotOperator] = []
        var ok: [CopilotOperator] = []
        for op in operators {
            if op.isMissing {
                missing.append(op)
            } else if op.isGap {
                gap.append(op)
            } else {
                ok.append(op)
            }
        }
        return missing + gap + ok
    }

    /// 作业集合并去重干员列表（优先取待打关，按最差状态合并，异常干员置前）。
    static func mergedOperators(for option: CopilotManualOption) -> [CopilotOperator] {
        let selectedSet = Set(option.selected)
        let targetJobs = option.jobs.filter { selectedSet.contains($0.id) }
        let source = targetJobs.isEmpty ? option.jobs : targetJobs
        var order: [String] = []
        var table: [String: CopilotOperator] = [:]
        for job in source {
            for op in job.operatorList {
                let key = op.id
                if let existing = table[key] {
                    if severity(op.state) > severity(existing.state) {
                        table[key] = op
                    }
                } else {
                    order.append(key)
                    table[key] = op
                }
            }
        }
        return sortedOperators(order.compactMap { table[$0] })
    }

    private static func severity(_ state: String) -> Int {
        switch state {
        case "missing": 2
        case "gap": 1
        default: 0
        }
    }
}

// MARK: - 作业 / 作业集卡片（v5 .jcard）

struct CopilotJobCard: View {
    let title: String
    let author: String
    let operators: [CopilotOperator]
    let isUsable: Bool
    let isCleared: Bool
    let isExpanded: Bool
    let ctaTitle: String
    let ctaEnabled: Bool
    let isLaunching: Bool
    let fallbackReason: String?
    let onToggle: () -> Void
    let onLaunch: () -> Void

    private var missingNames: [String] {
        operators.filter(\.isMissing).map(\.name)
    }

    private var gapDescriptions: [String] {
        operators.filter(\.isGap).map { op in
            op.gap.isEmpty ? op.name : "\(op.name) \(op.gap)"
        }
    }

    private var borderColor: Color {
        guard isExpanded else { return .clear }
        return isUsable ? Palette.accent : Palette.hairline
    }

    private var chevronColor: Color {
        if !isExpanded { return Palette.secondary.opacity(0.5) }
        return isUsable ? Palette.accent : Palette.secondary.opacity(0.7)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            if !operators.isEmpty {
                OperatorAvatarStrip(operators: operators, expanded: isExpanded)
            }
            if isExpanded {
                expandedArea
            }
        }
        .padding(.top, 13)
        .padding(.horizontal, 15)
        .padding(.bottom, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Palette.card, in: .rect(cornerRadius: 22, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 22, style: .continuous)
                .strokeBorder(borderColor, lineWidth: 1.5)
        }
        .opacity(!isUsable && !isExpanded ? 0.86 : 1)
        .contentShape(.rect(cornerRadius: 22, style: .continuous))
        .onTapGesture(perform: onToggle)
        .accessibilityElement(children: .contain)
        .accessibilityAddTraits(isExpanded ? .isSelected : [])
    }

    private var header: some View {
        HStack(alignment: .center, spacing: 8) {
            Text(title)
                .scaledFont(size: 15.5, weight: .bold)
                .foregroundStyle(Color.primary)
                .lineLimit(1)
                .minimumScaleFactor(0.85)
                .layoutPriority(2)
            Spacer(minLength: 10)
            if !author.isEmpty {
                Text(author)
                    .scaledFont(size: 13, weight: .semibold)
                    .foregroundStyle(Palette.secondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            Image(systemName: "chevron.down")
                .font(.system(size: 12, weight: .bold))
                .foregroundStyle(chevronColor)
                .rotationEffect(.degrees(isExpanded ? 180 : 0))
                .accessibilityHidden(true)
        }
        .padding(.bottom, operators.isEmpty && !isExpanded ? 0 : 10)
    }

    @ViewBuilder private var expandedArea: some View {
        if isUsable && !isCleared {
            Button(action: onLaunch) {
                Group {
                    if isLaunching {
                        ProgressView().tint(.white)
                    } else {
                        Text(ctaTitle)
                            .scaledFont(size: 15.5, weight: .bold)
                            .lineLimit(1)
                            .minimumScaleFactor(0.8)
                    }
                }
                .foregroundStyle(ctaEnabled ? Color.white : Palette.secondary)
                .frame(maxWidth: .infinity)
                .frame(height: 44)
                .background(ctaEnabled ? Palette.accent : Palette.ghost, in: .capsule)
                .contentShape(.capsule)
            }
            .buttonStyle(.plain)
            .disabled(!ctaEnabled || isLaunching)
            .padding(.top, 14)
        } else if !isUsable {
            unusableReasons
        } else if isCleared {
            VStack(alignment: .leading, spacing: 0) {
                Hairline().padding(.bottom, 10)
                Text("本关本期已全通")
                    .scaledFont(size: 13, weight: .regular)
                    .foregroundStyle(Palette.secondary)
            }
            .padding(.top, 12)
        }
    }

    private var unusableReasons: some View {
        VStack(alignment: .leading, spacing: 5) {
            Hairline().padding(.bottom, 5)
            if !missingNames.isEmpty {
                reasonLine(label: "干员未拥有：", detail: missingNames.joined(separator: "、"))
            }
            if !gapDescriptions.isEmpty {
                reasonLine(label: "练度不足：", detail: gapDescriptions.joined(separator: "、"))
            }
            if missingNames.isEmpty && gapDescriptions.isEmpty, let fallbackReason, !fallbackReason.isEmpty {
                Text(fallbackReason)
                    .scaledFont(size: 13, weight: .regular)
                    .foregroundStyle(Palette.secondary)
            }
        }
        .padding(.top, 12)
    }

    private func reasonLine(label: String, detail: String) -> some View {
        let head = Text(label).fontWeight(.semibold).foregroundStyle(Color.primary)
        let body = Text(detail).fontWeight(.regular).foregroundStyle(Palette.secondary)
        return Text("\(head)\(body)")
            .scaledFont(size: 13)
            .fixedSize(horizontal: false, vertical: true)
    }
}
