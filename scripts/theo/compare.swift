// Run from the repository root on macOS with Apple Intelligence available.
import Foundation
import FoundationModels

let document = try String(contentsOfFile: "docs/reference/role-mode.md", encoding: .utf8)
let sections = document.components(separatedBy: "\n## ").dropFirst()
let index = sections.map { String($0.prefix { $0 != "\n" }) }.joined(separator: "\n")
let summary = """
collab is the default. Tier decides in collab. In assist and solo the directly
prompted side leads. In assist the peer advises, in solo it stays out unless asked.
main selects the conversation pane for display only. Each project stores mode in
.local/role-mode.json. Unreadable files default to collab. Display queries have a
four second outer timeout and three second router deadline.
"""
let tasks = [
    ("What mode applies if the mode file is unreadable?", "State", "collab"),
    ("Which field selects the conversation pane for display only?", "Modes", "main"),
    ("How many seconds is the helper's outer query timeout? Use a digit.", "Bounded display queries", "4")
]
let model = SystemLanguageModel.default
for (name, source) in [("full", document), ("summary", summary), ("index", index)] {
    for (question, heading, expected) in tasks {
        let excerpt = sections.first { $0.hasPrefix(heading + "\n") }!
        let material = name == "index" ? source + "\n" + excerpt : source
        let prompt = material + "\nAnswer with one word or digit only. " + question
        let session = LanguageModelSession(model: model)
        let start = Date()
        let answer = try await session.respond(to: prompt, options: .init(sampling: .greedy))
        let elapsed = Date().timeIntervalSince(start)
        let tokens = try await model.tokenCount(for: session.transcript)
        let value = answer.content.trimmingCharacters(in: .whitespacesAndNewlines)
        print(name, heading, value, value == expected, tokens, elapsed)
    }
}
