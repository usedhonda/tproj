// Three ways to hand a document to an on-device model, scored on fixed answers.
// Run from the repository root: swift scripts/theo-audit/delivery.swift
// Unlike a hand-picked excerpt, the summary is written and the section is chosen by
// the model itself, without seeing the expected answers. Their tokens are counted.
import Foundation
import FoundationModels

setvbuf(stdout, nil, _IOLBF, 0)

struct Task { let doc: String, question: String, accepted: [String] }
let role = "role-mode", muse = "muse-msg-connector", cache = "remote-cache"
let tasks = [
    Task(doc: role, question: "Which mode applies when the mode file is unreadable?", accepted: ["collab"]),
    Task(doc: role, question: "What does declaring plain collab do to the state file? Answer: creates, deletes or keeps.", accepted: ["deletes", "delete"]),
    Task(doc: role, question: "Is the mode file cached into pane options? Answer yes or no.", accepted: ["no"]),
    Task(doc: role, question: "For how many seconds is successful JSON cached by the query helper? Use a digit.", accepted: ["3"]),
    Task(doc: muse, question: "After how many seconds awaiting consumption is one stalled-work wake sent? Use digits.", accepted: ["180"]),
    Task(doc: muse, question: "Does the metadata_only mode acknowledge messages? Answer yes or no.", accepted: ["no"]),
    Task(doc: muse, question: "How many seconds apart does the hook poll? Use digits.", accepted: ["15"]),
    Task(doc: muse, question: "Exactly how many mailbox tools are allowed? Use a digit.", accepted: ["8"]),
    Task(doc: cache, question: "Does tick ever call the sender for Cdx? Answer yes or no.", accepted: ["no"]),
    Task(doc: cache, question: "What is the largest allowed number of hours? Use digits.", accepted: ["12"]),
    Task(doc: cache, question: "Which file mode does the host-local configuration have? Use four digits.", accepted: ["0600"]),
    Task(doc: cache, question: "If a read fails, should the GUI show Off or unavailable?", accepted: ["unavailable"]),
]
let model = SystemLanguageModel.default
var tokens: [String: Int] = [:], correct: [String: Int] = [:], seconds: [String: Double] = [:]

@MainActor func ask(_ method: String, _ prompt: String) async -> String {
    let session = LanguageModelSession(model: model), start = Date()
    defer { seconds[method, default: 0] += Date().timeIntervalSince(start) }
    do {
        let answer = try await session.respond(to: prompt, options: .init(samplingMode: .greedy)).content
        tokens[method, default: 0] += try await model.tokenCount(for: session.transcript)
        return answer.trimmingCharacters(in: .whitespacesAndNewlines)
    } catch { return "ERROR \(String(describing: error).prefix(60))" }
}
@MainActor func grade(_ method: String, _ task: Task, _ material: String) async {
    let answer = await ask(method, material + "\n\nAnswer with one word or number only. " + task.question)
    let value = answer.lowercased().trimmingCharacters(in: .punctuationCharacters)
    let pass = task.accepted.contains(value)
    correct[method, default: 0] += pass ? 1 : 0
    print(method, task.doc, pass ? "pass" : "FAIL", value.prefix(70), "expected", task.accepted[0])
}

for name in [role, muse, cache] {
    let text = try String(contentsOfFile: "docs/reference/\(name).md", encoding: .utf8)
    let parts = text.components(separatedBy: "\n## ")
    let sections = Dictionary(parts.enumerated().map { ($0.offset, $0.element) }, uniquingKeysWith: { a, _ in a })
    let index = parts.enumerated().map { "\($0.offset): \($0.element.prefix { $0 != "\n" })" }.joined(separator: "\n")
    let summary = await ask("summary", text + "\n\nSummarize the rules, limits and numbers above in at most 250 words.")
    for task in tasks where task.doc == name {
        await grade("full", task, text)
        await grade("summary", task, summary)
        let pick = await ask("index", index + "\n\nWhich section number answers this? Reply with the number only. " + task.question)
        let chosen = Int(pick.filter(\.isNumber)).flatMap { sections[$0] } ?? ""
        print("picked", pick.prefix(20), chosen.isEmpty ? "NO SECTION" : chosen.prefix { $0 != "\n" })
        await grade("index", task, chosen)
    }
}
for method in ["full", "summary", "index"] {
    print("TOTAL", method, "\(correct[method, default: 0])/\(tasks.count)", "tokens", tokens[method, default: 0],
          "seconds", (seconds[method, default: 0] * 10).rounded() / 10)
}
